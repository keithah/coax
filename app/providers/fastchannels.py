"""FastChannels (FC): catalog, and the state coax keeps about it.

FC is a local aggregator with no sign-in. Its channels come from /api/channels (paged), the source display names
from /api/sources. Only usable channels are offered: active, approved or still in review, not a duplicate, HLS, no DRM bridge. A channel
coax already uses stays in the catalog with a short reason in "fc_state" so the user sees why it stopped working.

DRM channels use the first matching bridge playlist. Each tuner has a stable line ID
(bridge, bridge-2, ...) and its own tune limit. Legacy addresses expand to <address>/channels.m3u8.
A line with playlist=True stores the full URL, including extensionless FastChannels feed paths.

State file {data_dir}/cache/fastchannels-<provider_id>.json:
  {"resolved": {fc_id: {"play_url", "xmltv_id", and when a preview carries them, for the Kodi handoff:
                        "preview_url", "license_url", "license_type" (an explicit value or Widevine derived
                        from the manifest's key system), "manifest_kind" ("dash" when the manifest is DASH),
                        "manifest_own" (true when FC serves the manifest itself: the DRM relay plays no such channel),
                        "rewind_seconds" (playlist depth), "rewind_at" (when the manifest was read),
                        "rewind_retry_at" (retry an unavailable variant on a later sync),
                        "widevine" (beside FairPlay's fields: the same fields of the source's Widevine stream, {} when it
                        has none, missing when FC could not be asked yet) and "widevine_at" (when FC said so),
                        "license_headers"/"custom_headers", "drm_unfetchable": true when the preview's manifest
                        candidate did not answer anonymously as a DRM playlist}},
   "owned": [fc_id], "in_use": [fc_id],
   "sync": {"at": iso, "error": str, "enabled": int, "disabled": int, "owned": int},
   "provider": provider id, "server": FC address (so what coax turned on can be turned off after the provider goes),
   "plain_guide": true when FC's native output is off (see GUIDE),
   "rewind_seconds": {system, server and source: estimated seconds, plus channel: {source, at, seconds}},
   "rewind": [server and source] a FairPlay play found to keep history before live (see rewind_mark),
   "drm": {fc_id: when} coax's engine found DRM-protected, for DRM_FOR seconds (see mark_drm),
   "bridged": {fc_id: play URL at the bridge} from the last catalog read that reached the bridge,
   "bridge_lines": {fc_id: line id} (defaults to BRIDGE_LINE for old caches),
   "bridge_spare": {fc_id: [play URL, line id]} what a bridge lists and FC does not flag as DRM: unused until mark_drm}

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
from functools import cached_property
from urllib.parse import parse_qs, quote, urljoin, urlsplit


def _abs_url(root, play):
    """play made absolute against the provider base: a scheme at the START means absolute
    (a :// deeper in the string is just a query value), protocol-relative takes the base
    scheme, anything else joins with exactly one slash."""
    if not play:
        return play or ""
    try:
        parts = urlsplit(play)
    except ValueError:
        parts = None   # malformed (bad IPv6 literal etc.): treat as relative, join below
    if parts is not None and parts.scheme:
        return play
    if play.startswith("//"):
        try:
            scheme = urlsplit(root).scheme
        except ValueError:
            return play
        return scheme + ":" + play if scheme else play
    return root.rstrip("/") + "/" + play.lstrip("/")

import requests
import urllib3

from app import rewind
from app.recordings.dash import history as dash_history
from . import catalog, fclog, m3u
from .net import RETRY_STATUSES, ProviderError, ResponseTooLarge, get, get_json, read_body, read_json, send

log = logging.getLogger("coax.providers")

PER_PAGE = 500
MAX_PAGES = 200   # a runaway "pages" value must not loop forever
_SAFE_ID = re.compile(r"[^A-Za-z0-9_.-]")
# A tune or a backup lookup that meets a channel coax has not resolved yet asks FC itself, but only briefly: the engine
# reads its backup list with a 5 s timeout, and Channels DVR gives a tune 20 s. After a failed ask, tunes leave that FC
# alone for DOWN_FOR seconds (the syncer keeps trying), so a down FC costs one short wait, not one per stream.
TUNE_DEADLINE = 3.0
PLAYLIST_DEADLINE = 120   # whole-playlist reads (bridge, feed): past this the answer is not trusted
GUIDE = "/feeds/default/native"     # FC's built-in feed of all enabled channels: <GUIDE>/m3u and <GUIDE>/epg.xml
DOWN_FOR = 30.0
_down = {}   # provider id -> time.monotonic() until which a tune does not ask FC
# The Kodi DRM pairing check inside resolve(): bounded manifest reads (body cap and an overall deadline of its
# own, still capped by the caller's deadline when it has one). Only a resolve whose preview carried a license_url
# pays it; clear channels are unchanged. fcsync resolves bridged channels under its per-run cap
# (BRIDGED_RESOLVE_PER_RUN), populating this capture during normal catalog syncs.
DRM_PAIR_DEADLINE = 10.0
DRM_PAIR_CAP = 1 << 20
SYNC_MANIFEST_CAP = 16 << 20   # like the recorder, allow hours of segments with signed URLs
REWIND_FOR = 7 * 86400   # discard playback samples older than a full capture cycle
WIDEVINE_FOR = 7 * 24 * 3600   # what FC said about the Widevine beside a FairPlay stream: asking can open a session at the source
HISTORY_RETRY = 3600   # a temporary failure of a variant with a master session key
PREVIEW_HISTORY_FOR = 2 * WIDEVINE_FOR   # allow one failed weekly measurement, without renewing its timestamp
NO_WIDEVINE_FOR = 24 * 3600   # a refusal is no Widevine too, and ends with a new plan or sign-in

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
            "drm": {}, "bridged": {}, "bridge_lines": {}, "bridge_spare": {}, "capture_cursor": 0, "no_server_reported": False,
            "rewind": [], "rewind_seconds": {}}


class _Snapshot(dict):
    """Identify the file we read without adding metadata to the saved JSON."""

    def __init__(self, state, handle):
        super().__init__(state)
        self.stat = os.fstat(handle.fileno())

    def current(self, pid):
        try:
            latest = os.stat(state_path(pid))
        except OSError:
            return False
        return os.path.samestat(self.stat, latest) and self.stat.st_mtime_ns == latest.st_mtime_ns


def load_state(provider_id):
    state = _empty_state()
    try:
        with open(state_path(provider_id), "r", encoding="utf-8") as handle:
            saved = json.load(handle)
            state = _Snapshot(state, handle)
    except (OSError, ValueError):
        return state
    if isinstance(saved, dict):
        for key, default in state.items():
            if isinstance(saved.get(key), type(default)):
                state[key] = saved[key]
    for entry in state["resolved"].values():
        if isinstance(entry, dict) and "widevine" in entry and not isinstance(entry["widevine"], dict):
            entry.pop("widevine")
            entry.pop("widevine_at", None)
    _expire_rewind(state["rewind_seconds"])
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
    _bridged.pop(str(provider_id), None)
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


def _get(provider, path, label, params=None, deadline=None, stream=False):
    """GET from FC, with a 401 or 403 said as the sign-in coax cannot do."""
    try:
        return get(base(provider) + path, provider, params=params, label=label, deadline=deadline, stream=stream)
    except ProviderError as exc:
        if "(HTTP 401)" in str(exc) or "(HTTP 403)" in str(exc):
            raise ProviderError("FastChannels asked for a sign-in; coax needs FastChannels without a sign-in")
        raise


def _get_json(provider, path, label, params=None, deadline=None):
    if deadline is None:
        deadline = time.monotonic() + 120
    try:
        return get_json(lambda: _get(provider, path, label, params=params, deadline=deadline, stream=True),
                        deadline, label)
    except ValueError:
        raise ProviderError("%s did not answer JSON; is the address a FastChannels server?" % label)


EXTERNAL_API = "/api/external-player/v1/"
PLAYBACK_ERRORS = {400: ("bad_request",), 404: ("not_available",), 409: ("drm_not_available",),
                   410: ("retired",), 502: ("sign_in_needed", "not_in_plan", "provider_error")}


class PlaybackError(ProviderError):
    def __init__(self, status=502, code="provider_error"):
        super().__init__("FastChannels external tuner: %s (HTTP %d)" % (code, status))
        self.status, self.code = status, code


def _external(provider, endpoint, body=None):
    """Bearer auth only on these fixed endpoints, never on a redirect or a player URL."""
    label = "FastChannels external tuner"
    end = time.monotonic() + (20 if body else 120)
    try:
        with send("POST" if body else "GET", base(provider) + EXTERNAL_API + endpoint, provider,
                  headers={"Authorization": "Bearer " + provider["external_token"]}, json_body=body,
                  follow=False, stream=True, deadline=end, label=label) as resp:
            status = resp.status_code
            if status in (401, 503):
                raise PlaybackError(status, "invalid_token" if status == 401 else "api_disabled")
            data = read_json(resp, end, label, 65536 if body else 64 << 20)
    except PlaybackError:
        raise
    except (ProviderError, OSError, ValueError, urllib3.exceptions.HTTPError):
        raise PlaybackError() from None
    if not isinstance(data, dict):
        raise PlaybackError()
    if status != 200:
        code = data.get("code")
        if code in PLAYBACK_ERRORS.get(status, ()):
            raise PlaybackError(status, code)
        raise PlaybackError()
    if data.get("version") != 1:
        raise PlaybackError()
    return data


def external_only(provider):
    return bool(provider.get("external_token") and not provider.get("external_mixed"))


def external_catalog(provider):
    features = _external(provider, "capabilities").get("capabilities")
    if not isinstance(features, list) or "playback" not in features:
        raise ProviderError("FastChannels does not advertise external tuner playback")
    rows = _external(provider, "channels").get("channels")
    if not isinstance(rows, list):
        raise PlaybackError()
    groups, streams = [], []
    for row in rows:
        if (not isinstance(row, dict) or not isinstance(row.get("drm"), list)
                or any(row.get(key) is not None and not isinstance(row[key], str)
                       for key in ("group", "name", "tvg_id", "logo_url"))):
            raise PlaybackError()
        systems = [s for s in ("fairplay", "widevine") if s in row["drm"]]
        if not systems:
            continue
        source, cid = row.get("source"), row.get("channel_id")
        if not all(isinstance(x, str) and x for x in (source, cid)):
            raise PlaybackError()
        group = row.get("group") or source
        if group not in groups:
            groups.append(group)
        streams.append({"stream_id": "external:%s:%s" % (quote(source, safe=""), quote(cid, safe="")),
                        "name": row.get("name") or cid, "group": group, "num": str(row.get("number") or ""),
                        "logo": _abs_url(base(provider), row.get("logo_url")), "tvg_id": row.get("tvg_id") or "",
                        "station_id": str(row.get("gracenote_id") or ""), "url": "", "fc_state": "",
                        "external": {"source": source, "channel_id": cid, "systems": systems}})
    return {"groups": groups, "streams": streams}


def content_template(rule):
    if rule == "after_scheme":
        return "{SKD-ID}"
    if rule == "key_uri":
        return "{SKD}"
    if isinstance(rule, str) and re.fullmatch(r"query:[A-Za-z0-9_.~-]+", rule):
        return "{SKD-PARAM:%s}" % rule[6:]
    raise PlaybackError()


def playback(provider, entry, system):
    """Only validated player addresses and client metadata live for the duration of the tune."""
    from app import drmrelay
    data = _external(provider, "playback", {"source": entry["source"], "channel_id": entry["channel_id"],
                                            "drm": system})
    drm, kind = data.get("drm"), data.get("stream_type")
    if not isinstance(drm, dict) or drm.get("type") != system or kind not in ("hls", "dash"):
        raise PlaybackError()

    def address(value, manifest=False):
        if not isinstance(value, str) or not value or not value.isascii() or any(ord(c) <= 32 for c in value):
            raise PlaybackError()
        try:
            parts = urlsplit(value)
            if parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None or "\\" in value:
                raise PlaybackError()
            if drmrelay.at_fastchannels(provider, value) or (manifest and drmrelay.public(value)):
                return value
        except ValueError:
            pass
        raise PlaybackError()

    result = {"manifest": address(data.get("stream_url"), True), "kind": kind,
              "license": address(drm.get("license_url")), "headers": {}}
    if system == "fairplay":
        if kind != "hls":
            raise PlaybackError()
        result.update(certificate=address(drm.get("certificate_url")), content_id=content_template(drm.get("content_id")))
    return result


def list_channels(provider):
    """Every channel FC knows, all pages. A channel coax found DRM-protected (mark_drm) and FC has not flagged reads as
    FC's own DRM flag, so the catalog and the syncer treat it as DRM."""
    channels = []
    page = 1
    deadline = time.monotonic() + 600   # one overall budget for the whole paged read
    while page <= MAX_PAGES:
        data = _get_json(provider, "/api/channels", "FastChannels channels",
                         params={"page": page, "per_page": PER_PAGE}, deadline=deadline)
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
            channel["fc_reason"] = channel.get("disable_reason")   # FC's own, for the syncer
            channel["disable_reason"] = SEEN_DRM
    return channels


SEEN_DRM = "DRM: found by coax"   # read by drm() and channel_state() like FC's own "DRM:<type>"
DRM_FOR = 7 * 24 * 3600   # a mark lapses after a week: a channel FC stops encrypting comes back; one still DRM is
                          # marked again by the engine within one playlist read of its next tune


def drm_marks(state, now=None):
    """FC ids with a DRM mark that has not lapsed."""
    now = time.time() if now is None else now
    return {i for i, t in state["drm"].items() if isinstance(t, (int, float)) and now - t < DRM_FOR}


BRIDGE_LINE = "bridge"   # id of the FastChannels provider's DRM bridge line; its server is the bridge's address
BRIDGE_PLAYLIST = "/channels.m3u8"
# Provider ID to BridgeRoutes. The hub reads URLs and their tuner IDs together on every tune.
_bridged = {}


def spare(provider, state):
    """FC ids mark_drm can move to a bridge: listed by one that is switched on, and not known to be DRM."""
    active = {line["id"] for line in _active_bridges(provider)}
    return {sid for sid, (_play, owner) in state["bridge_spare"].items() if owner in active}


def is_bridge(line_id):
    return bool(re.fullmatch(r"bridge(?:-[0-9]+)?", str(line_id)))


def bridge_lines(provider):
    """All configured tuners, including disabled ones for the provider editor."""
    return [l for l in (provider or {}).get("lines") or []
            if isinstance(l, dict) and is_bridge(l.get("id")) and (l.get("server") or "").strip()]


def _active_bridges(provider):
    return [line for line in bridge_lines(provider) if line.get("enabled", True)]


def playlist_url(line):
    address = line["server"].strip()
    return address if line.get("playlist") else address.rstrip("/") + BRIDGE_PLAYLIST


def bridge_stop_url(line, url):
    """Only the configured bridge origin may receive a stop. A playlist can list arbitrary hosts."""
    if not line or not is_bridge(line.get("id")):
        return None
    try:
        base, play = urlsplit(line.get("server") or ""), urlsplit(url)
        if play.scheme not in ("http", "https") or not play.hostname or play.username is not None:
            return None
        if (base.scheme, base.hostname, base.port) != (play.scheme, play.hostname, play.port):
            return None
    except ValueError:
        return None
    match = re.fullmatch(r"/fc/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.:-]+)/playlist[.]m3u8", play.path)
    if match:
        return "%s://%s/t/fc-%s-%s/stop" % (play.scheme, play.netloc.lower(), *match.groups())


def stop_bridge(target, user_agent):
    """The bridge checks the client address and User-Agent. Leave other clients' tunes alone."""
    try:
        response = requests.post(target, headers={"User-Agent": user_agent}, allow_redirects=False,
                                 timeout=(0.5, 1))
        if response.status_code not in (200, 404, 409):
            log.warning("Bridge stop returned HTTP %s", response.status_code)
    except requests.RequestException as exc:
        # The bridge drops the slot before waiting for its worker. Never retry against a later tune.
        log.warning("Bridge stop did not answer (%s)", type(exc).__name__)


def bridge_settings(provider):
    return tuple((line["id"], playlist_url(line), line.get("bridge_format", "auto"))
                 for line in _active_bridges(provider))


def bridge_rows(provider):
    """The editor and provider cards use the same expanded URLs as catalog refresh."""
    return [{"url": playlist_url(line), "max_streams": line.get("max_streams", 1),
             "format": line.get("bridge_format", "auto")} for line in bridge_lines(provider)]


def retain_routes(before, provider):
    """Keep the last good routes for unchanged tuners, including during an outage."""
    pid = provider["id"]
    previous = {line["id"]: playlist_url(line) for line in _active_bridges(before)}
    keep = {line["id"] for line in _active_bridges(provider)
            if previous.get(line["id"]) == playlist_url(line)}
    with state_lock(pid):
        state = load_state(pid)
        routes = BridgeRoutes(state["bridged"], state["bridge_lines"]).for_lines(keep)
        spare = {sid: s for sid, s in state["bridge_spare"].items() if s[1] in keep}
        state.update(bridged=dict(routes), bridge_lines=routes.owners, bridge_spare=spare)
        save_state(pid, state)
        _bridged[str(pid)] = routes


def publish_routes(pid, changes, commit_catalog=None):
    """Merge only catalog fields so concurrent resolver and sync writes survive. Returns the FC ids new at a bridge."""
    with state_lock(pid):
        state = load_state(pid)
        # Found DRM since the refresh read the marks: at the bridge already (mark_drm), and it stays there.
        for sid in drm_marks(state) & set(changes.get("bridge_spare", ())):
            play, owner = changes["bridge_spare"][sid]
            changes = dict(changes, bridged={**changes["bridged"], sid: play},
                           bridge_lines={**changes["bridge_lines"], sid: owner},
                           bridge_spare={i: s for i, s in changes["bridge_spare"].items() if i != sid})
        changed = any(state[key] != value for key, value in changes.items())
        if changed:
            # A tune must keep reading the committed routes while the two files are replaced.
            # Seed a cold cache before writing so a failed catalog commit cannot expose staged URLs.
            _bridged.setdefault(str(pid), BridgeRoutes(state["bridged"], state["bridge_lines"]))
            save_state(pid, dict(state, **changes))
        if commit_catalog:
            try:
                commit_catalog()
            except Exception:
                if changed:
                    save_state(pid, state)
                raise
        _bridged[str(pid)] = BridgeRoutes(changes["bridged"], changes["bridge_lines"])
        return set(changes["bridged"]) - set(state["bridged"])


class BridgeRoutes(dict):
    """Publish URLs and tuner ownership together, keeping the legacy id-to-URL mapping."""
    def __init__(self, urls, owners):
        super().__init__(urls)
        self.owners = {sid: owners.get(sid, BRIDGE_LINE) for sid in urls}
        self.line_ids = set(self.owners.values())

    def for_lines(self, active):
        # An edit or restart can leave a previous tuner's routes visible until the next refresh.
        if self.line_ids <= active:
            return self
        return BridgeRoutes({sid: url for sid, url in self.items() if self.owners[sid] in active}, self.owners)


class TuneSnapshot(dict):
    """Pin the published routes to one hub operation, including its line and format checks.

    Refresh replaces the whole BridgeRoutes object. Keep a reference outside the provider's
    fields so the URLs never become part of config or its serialized form.
    """
    @cached_property
    def routes(self):
        return _published_routes(self)


def bridged(provider):
    """Last committed play URLs by FC channel ID, or an empty map without enabled bridge lines."""
    return provider.routes if isinstance(provider, TuneSnapshot) else _published_routes(provider)


def _published_routes(provider):
    active = {line["id"] for line in _active_bridges(provider)}
    if not active:
        return {}
    pid = str(provider.get("id"))
    if pid not in _bridged:
        state = load_state(pid)
        _bridged.setdefault(pid, BridgeRoutes(state["bridged"], state["bridge_lines"]))
    return _bridged[pid].for_lines(active)


def forget_bridged(provider_id):
    """Drop the in-memory copy (call under state_lock, after the state's "bridged" changed)."""
    _bridged.pop(str(provider_id), None)


def bridge_format(play, hint):
    """Use the same transport for catalog rows and tunes from persisted routes."""
    # A numeric FastChannels path is not evidence of an Xtream TS stream.
    # An Xtream-shaped path suggests an HLS alternative, but a TS-only
    # bridge may not serve it. Only a literal playlist always requires HLS.
    try:
        path = urlsplit(play).path.lower().rstrip("/")
    except ValueError:
        return "hls"
    auto_ts = hint == "auto" and path.endswith(".ts") and not m3u.has_hls_form(play)
    return "ts" if not path.endswith(".m3u8") and (hint == "ts" or auto_ts) else "hls"


def routed_format(provider, stream_id):
    """A cached route can outlive the catalog or a format edit. Prefer its current tuner."""
    routes = bridged(provider)
    sid = str(stream_id)
    if sid in routes:
        owner = getattr(routes, "owners", {}).get(sid, BRIDGE_LINE)
        for line in bridge_lines(provider):
            if line["id"] == owner:
                return bridge_format(routes[sid], line.get("bridge_format", "auto"))
    return None


def line_serves(provider, line, fc_id):
    return _serves(bridged(provider), line, str(fc_id))


def _serves(routes, line, fc_id):
    lid = (line or {}).get("id")
    if fc_id not in routes:
        return not is_bridge(lid)
    return lid == getattr(routes, "owners", {}).get(fc_id, BRIDGE_LINE)


def _playlist_body(fetch, label):
    """The playlist body and final URL, fetched and read under one retry (CodeRabbit review, PR #43): streaming the read
    after get() returned means a connection dropping mid-body is not covered by net.get's retry loop, so the
    pair retries together once. A second dropped body is a provider error so a failed guide
    leaves streams playable and a failed bridge retains its last routes. A 404 from the request itself never retries (the feed fallback keys on it)."""
    for attempt in range(2):
        resp = fetch()
        try:
            return read_body(resp, time.monotonic() + PLAYLIST_DEADLINE, label, m3u.DOWNLOAD_CAP), resp.url
        except (requests.RequestException, urllib3.exceptions.HTTPError, OSError):
            # A dropped connection mid-body: retry the pair once. ProviderError (deadline, size cap) is
            # deterministic, so it propagates without a wasted second attempt.
            if attempt:
                raise ProviderError(f"{label} body could not be read") from None
            log.warning("%s: body read failed, retrying once", label)
        finally:
            resp.close()
    raise ProviderError("%s not read" % label)   # unreachable: the loop returns or raises


def bridge_entries(provider, line):
    url = playlist_url(line)
    # Streamed and capped (Dec 2026 review): resp.content would read a hostile bridge's endless body whole.
    body, final_url = _playlist_body(
        lambda: get(url, provider, label="DRM bridge playlist", stream=True, sensitive_url=True),
        "DRM bridge playlist")
    if not body.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"#EXTM3U"):
        # An error or proxy page, or a bridge still starting: not a list of no channels.
        raise ProviderError("the DRM bridge answered with something other than a playlist")
    return m3u.parse_bytes(body)["entries"], final_url


def _number_keys(channels):
    """Reserve internal numbers first. Never give a shared alternate to two channels."""
    keys = {}
    for field in ("number", "pinned_chno", "provider_number"):
        candidates = {}
        for ch in channels:
            if field == "provider_number" and (ch.get("number_pinned") or ch.get("pinned_chno")):
                continue
            number = str(ch.get(field) or "")
            if number and ch.get("name") and ch.get("id") is not None:
                candidates.setdefault((number, ch["name"]), set()).add(str(ch["id"]))
        for key, ids in candidates.items():
            keys.setdefault(key, next(iter(ids)) if len(ids) == 1 else None)
    return keys


def http_origin(parts):
    port = parts.port
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    return parts.scheme, parts.hostname, port


def _bridge_matches(line, entries, by_id, keys, fc_base, final_url=None, *, require_channels=False):
    url = playlist_url(line)
    feed = urlsplit(url)
    fc = urlsplit(fc_base)
    own_feed = (http_origin(feed) == http_origin(fc)
                and feed.path.startswith(fc.path.rstrip("/") + "/feeds/") and "/m3u/" in feed.path)
    matches = {}
    has_channels = False
    for entry in entries:
        name = entry["tvg_name"] or entry["name"]
        if not entry["url"] or not name:
            continue
        if entry["num"]:
            has_channels = True
        try:
            play = (urljoin(final_url or url, entry["url"]) if line.get("playlist")
                    else _abs_url(url[:-len(BRIDGE_PLAYLIST)], entry["url"]))
            parts = urlsplit(play)
            if parts.scheme not in ("http", "https") or not parts.hostname or parts.port == 0:
                continue
        except ValueError:
            continue
        # FastChannels feed numbers can differ from the provider's, or be absent.
        direct = re.search(r"/play/[^/]+/(\d+)\.ts$", parts.path) if own_feed else None
        if direct:
            has_channels = True
            sid = direct[1]
            ch = by_id.get(sid)
            source = parse_qs(parts.query).get("src", [""])[0]
            if not ch or name != ch.get("name") or (source and source != ch.get("source_name")):
                continue
            rank = 0
        else:
            sid = keys.get((entry["num"], name))
            if sid not in by_id:
                continue
            rank = 1 if entry["num"] == str(by_id[sid].get("number")) else 2
        matches.setdefault(sid, {}).setdefault(rank, set()).add((play, entry["tvg_id"]))
    # A master playlist or a list of HLS segments can contain URLs but no channel keys.
    # A valid lineup that no longer matches any of our channels can still clear old routes.
    if require_channels and not has_channels:
        raise ProviderError("the DRM bridge answered with an empty channel list")
    for sid, ranked in matches.items():
        best = ranked[min(ranked)]
        if len(best) == 1:
            yield sid, best.pop()


def _routes(provider, channels, state, keys):
    """(play URLs, their line ids, guide ids, spare, errors). Routed: the channels FC plays through a bridge and those
    coax found DRM itself. A bridge also lists channels FC does not flag (every Fubo channel, clear ones it cannot play
    included): those are spare, for mark_drm."""
    live = drm_marks(state)     # read after list_channels: a mark set since is not on its rows yet
    marked = live | set(state["bridged"])   # FC's own later flag does not take one off a bridge that lists it
    by_id = {str(c["id"]): c for c in channels if c.get("id") is not None
             and (drm(c) != "no bridge" or str(c["id"]) in marked)}
    routes, owners, guides, failed, errors = {}, {}, {}, set(), []
    previous = {state["bridge_lines"].get(sid, BRIDGE_LINE) for sid in state["bridged"]}
    previous |= {owner for _play, owner in state["bridge_spare"].values()}
    for line in _active_bridges(provider):
        lid = line["id"]
        label = line.get("name") or "DRM bridge"
        try:
            # Old configs accepted malformed authorities. Isolate them before any request
            # and never parse the URL inside the failure handler.
            try:
                parts = urlsplit(playlist_url(line))
                if parts.scheme not in ("http", "https") or not parts.hostname or parts.port == 0:
                    raise ValueError
                label = f"{label} ({parts.hostname})"
            except ValueError:
                raise ProviderError("invalid playlist address") from None
            entries, final_url = bridge_entries(provider, line)
            for sid, (play, guide) in _bridge_matches(line, entries, by_id, keys, base(provider), final_url,
                                                      require_channels=lid in previous):
                if sid not in routes:
                    routes[sid], owners[sid], guides[sid] = play, lid, guide
        except ProviderError as exc:
            failed.add(lid)
            errors.append(f"{label}: {exc}")
            log.warning("DRM bridge %s of FastChannels provider %s failed (%s); keeping its last channel list",
                        lid, provider.get("id"), exc)
            continue
    # Prefer a fresh match on any line to stale data from an unavailable bridge.
    last = {**state["bridge_spare"],
            **{sid: [play, state["bridge_lines"].get(sid, BRIDGE_LINE)] for sid, play in state["bridged"].items()}}
    for sid, (play, owner) in last.items():
        if owner in failed and sid in by_id and sid not in routes:
            routes[sid], owners[sid] = play, owner
    spare = {sid: [routes.pop(sid), owners.pop(sid)] for sid in list(routes)
             if not drm(by_id[sid]) and sid not in live}
    for sid in spare:
        guides.pop(sid, None)
    return routes, owners, guides, spare, "; ".join(errors)


UNMARKS = {}   # (provider id, fc_id) -> times the mark was cleared by hand; a mark found before the last one is dropped
RESETS = {}    # provider id -> times it was pointed at another FC server; work begun before the last one is dropped


def resets(provider_id):
    return RESETS.get(str(provider_id), 0)


def new_server(provider_id):
    """The provider points at another FC server (call under state_lock): a sync or DRM mark begun before is stale."""
    RESETS[str(provider_id)] = resets(provider_id) + 1


def rewind_mark(provider, entry):
    """What is kept of a source that can rewind: "<server> <source>" ("sling" of "sling.abc"), "" when the entry names no
    source. The server is in it, so what one server's source did says nothing after the provider points at another."""
    source = (entry.get("xmltv_id") or "").partition(".")[0]
    return "%s %s" % (base(provider), source) if source else ""


def _depth(value):
    return value if type(value) is int and 0 <= value <= rewind.MAX_SECONDS else None


def _stamp(value):
    return value if type(value) in (float, int) and 0 < value < float("inf") else 0


def _measurement(row):
    if isinstance(row, dict) and _stamp(row.get("at")):
        return _depth(row.get("seconds"))
    return None


def _channel_prefix(source):
    """Quote the whole key so a source named 'sling free' cannot contribute to 'sling'."""
    return json.dumps(source) + " "


def _expire_rewind(depths):
    """Rebuild source minima when a playback sample expires, including channels no longer in the lineup."""
    cutoff = time.time() - REWIND_FOR
    expired = [key for key, row in depths.items() if isinstance(row, dict) and _stamp(row.get("at")) <= cutoff]
    if not expired:
        return
    for key in expired:
        del depths[key]
    for key in list(depths):
        if not isinstance(depths[key], dict):
            del depths[key]
    for row in list(depths.values()):
        source, depth = row.get("source"), _measurement(row)
        if isinstance(source, str) and depth:
            depths[source] = min(depths.get(source, depth), depth)


def _key_system(entry):
    return str(entry.get("license_type") or "").strip().lower()


def _rewind_keys(provider, entry, system):
    source = system + " " + rewind_mark(provider, entry)
    return source, _channel_prefix(source) + (entry.get("xmltv_id") or "")


def rewind_seconds(state, provider, entry, system, *, estimate=True):
    """A channel measurement beats an estimate. None is unknown, zero is known short."""
    source, channel = _rewind_keys(provider, entry, system)
    depths = state.get("rewind_seconds", {})
    beside = system == "widevine" and entry.get("widevine")
    preview = beside or entry
    # A Widevine HLS manifest with a FairPlay certificate can serve both systems (pvr.relay_drm).
    # A separate FairPlay preview cannot establish a window for a new Widevine companion.
    stored = _key_system(preview)
    shared = system == "fairplay" and stored == "widevine" and has_fairplay(entry)
    if stored and stored != system and not shared:
        preview = {}
    elif system == "widevine" and not beside and not stored and has_fairplay(entry):
        preview = {}
    seconds = _depth(preview.get("rewind_seconds"))
    if system == "fairplay" and preview.get("manifest_kind") == "dash":
        seconds = None
    captured = preview.get("rewind_at", entry.get("widevine_at" if beside else "captured_at")) or 0
    if _stamp(captured) and captured <= time.time() - PREVIEW_HISTORY_FOR:
        seconds = None
    played = depths.get(channel)
    measured = _measurement(played)
    if measured is not None and (seconds is None or played["at"] >= _stamp(captured)):
        return measured
    return seconds if seconds is not None or not estimate else _depth(depths.get(source))


def playback_depth(snapshot, provider, entry, system, seconds, early):
    """After crossing ten minutes, allow one segment of jitter before clearing that channel's window."""
    if seconds is None:
        return None
    if not early and rewind.KEEPS - 15 <= seconds < rewind.KEEPS:
        if rewind_seconds(snapshot or {}, provider, entry, system, estimate=False):
            return int(seconds)
    return rewind.guide_depth(seconds, early)


def _depth_changed(state, provider, entry, system, channel, seconds):
    sample = state["rewind_seconds"].get(channel)
    previous = _measurement(sample)
    # Renew a steady window once a day, not on every manifest poll.
    if previous is not None and time.time() - sample["at"] >= 86400:
        return True
    selected = rewind_seconds(state, provider, entry, system)
    # Record availability changes and large jumps immediately. Ignore one segment of jitter and
    # coalesce gradual changes (such as a growing event) to at most one write per minute.
    if any(n is None or bool(n) != bool(seconds) for n in (previous, selected)):
        return True
    delta = max(abs(n - seconds) for n in (previous, selected))
    return delta >= 300 or (delta > 15 and time.time() - sample["at"] >= 60)


def mark_rewind(provider, entry, seconds=None, system="fairplay", snapshot=None):
    """Learn each key system separately. Only FairPlay controls the existing source badge."""
    pid, mark = provider.get("id"), rewind_mark(provider, entry)
    if not mark or (seconds is not None and _depth(seconds) is None):
        return
    source, channel = _rewind_keys(provider, entry, system)
    prefix = _channel_prefix(source)
    # Playlist and DASH polls already loaded this state for authorization. Re-read only for a possible change.
    with state_lock(pid):
        if isinstance(snapshot, _Snapshot) and snapshot.current(pid):
            needs_mark = system == "fairplay" and seconds != 0 and mark not in snapshot["rewind"]
            if not needs_mark and (seconds is None or not _depth_changed(snapshot, provider, entry, system, channel, seconds)):
                return
        state = load_state(pid)
        depths = state["rewind_seconds"]
        changed = False
        if system == "fairplay" and seconds != 0 and mark not in state["rewind"]:
            state["rewind"].append(mark)
            changed = True
        if seconds is not None and _depth_changed(state, provider, entry, system, channel, seconds):
            depths[channel] = {"at": time.time(), "seconds": seconds, "source": source}
            # Conservative across channels, but a refilled playlist replaces its own earlier low.
            estimates = [depth for key, value in depths.items()
                         if key.startswith(prefix) and (depth := _measurement(value))]
            if estimates:
                depths[source] = min(estimates)
            else:
                depths.pop(source, None)
            changed = True
        if changed:
            save_state(pid, state)


def unmarks(provider, fc_id):
    """What a DRM mark found now is checked against when it is written (mark_drm's seen)."""
    return UNMARKS.get((str(provider.get("id")), str(fc_id)), 0), resets(provider.get("id"))


def mark_drm(provider, fc_id, seen=None):
    """coax's engine found this channel DRM-protected. When a bridge lists it, it plays there from now on: returns True.
    Otherwise, from the next catalog refresh, it reads as FC's own DRM flag (list_channels): listed only while a channel
    uses it, never turned on in FC. Playing it is left to the engine and Smart Standby. Lapses after DRM_FOR; Unblock
    or Undo of the stream's block clears it (unmark_drm). seen is unmarks() when the engine found it: a mark the user
    cleared since, or found before the provider was pointed at another FastChannels server, is not written: None."""
    pid, fc_id = provider.get("id"), str(fc_id)
    with state_lock(pid):
        state = load_state(pid)
        if seen is not None and seen != unmarks(provider, fc_id):
            return None
        play, owner = state["bridge_spare"].get(fc_id) or (None, None)
        moved = fc_id not in state["bridged"] and fc_id in spare(provider, state)
        live = drm_marks(state)
        if moved:
            state["bridged"][fc_id], state["bridge_lines"][fc_id] = play, owner
            del state["bridge_spare"][fc_id]
        if fc_id not in live:
            state["drm"] = {i: t for i, t in state["drm"].items() if i in live}   # lapsed marks go
            state["drm"][fc_id] = time.time()
        if moved or fc_id not in live:
            save_state(pid, state)
        if moved:
            _bridged[str(pid)] = BridgeRoutes(state["bridged"], state["bridge_lines"])
        at_bridge = fc_id in _published_routes(provider)   # not a hub snapshot's older ones
    if moved:
        log.info("FastChannels channel %s is DRM-protected; coax plays it through the DRM bridge now", fc_id)
    elif fc_id not in live and not at_bridge:
        log.warning("FastChannels channel %s is DRM-protected; coax leaves it out of the catalog for a week", fc_id)
    return at_bridge


def unmark_drm(provider, fc_id):
    """The user lifted the stream's block by hand: drop coax's DRM mark. The catalog lists it again at its next
    refresh. Returns whether it was dropped: a stream at a bridge keeps it."""
    pid, fc_id = provider.get("id"), str(fc_id)
    with state_lock(pid):
        UNMARKS[(str(pid), fc_id)] = UNMARKS.get((str(pid), fc_id), 0) + 1
        state = load_state(pid)
        if fc_id not in state["drm"] or fc_id in _published_routes(provider):
            return False   # at a bridge the mark is what keeps it there: its plain address is still DRM
        del state["drm"][fc_id]
        save_state(pid, state)
    log.info("FastChannels channel %s: DRM mark cleared by hand", fc_id)
    return True


def source_names(provider):
    """({source name: display name}, {display name: why FC's last read of that source failed})."""
    data = _get_json(provider, "/api/sources", "FastChannels sources")
    if isinstance(data, dict):
        data = data.get("sources")
    names, errors = {}, {}
    for source in data if isinstance(data, list) else []:
        if isinstance(source, dict) and source.get("name"):
            name = names[source["name"]] = source.get("display_name") or source["name"]
            error = fclog.source_error(source.get("last_error")) if source.get("is_enabled") is not False else ""
            if error:
                errors[name] = error
    return names, errors


LOG_LINES = 1000
LOG_LIMIT = 1 << 20    # bytes; FC's lines are about 150 each
LOG_DEADLINE = 5.0


def failure_reason(provider, fc_id):
    """What FC's own log says about why this channel does not play, or "" (see fclog.reason). One
    request, no retries. FC's log knows a channel by its source's name and its id there, which the guide id of a
    resolved channel is made of ("<source>.<id>", and no source name holds a dot). A bridged channel is never
    asked for: FC's log has no request of coax's for it."""
    if external_only(provider):
        return ""
    fc_id = str(fc_id)
    if fc_id in bridged(provider):
        return ""
    entry = load_state(provider.get("id"))["resolved"].get(fc_id) or {}
    source, _, channel_id = str(entry.get("xmltv_id") or "").partition(".")
    if not channel_id:
        return ""
    deadline = time.monotonic() + LOG_DEADLINE
    resp = send("GET", "%s/api/logs?n=%d" % (base(provider), LOG_LINES), provider, label="FastChannels log",
                deadline=deadline, follow=False, stream=True)
    try:
        data = read_json(resp, deadline, "FastChannels log", LOG_LIMIT) if resp.status_code == 200 else None
    finally:
        resp.close()
    return fclog.reason(data.get("lines") if isinstance(data, dict) else None, source, channel_id)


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


def feed_ids(provider, save=True, pending=None):
    """{(number, name): XMLTV id} of the channels in FC's feed. FC's XMLTV covers exactly these, under the feed's
    tvg-id; /api/channels gives no XMLTV id, but its "number" and "name" are the feed's tvg-chno and tvg-name, so the
    feed names the guide of a channel coax has not resolved yet. The native feed (GUIDE) answers 404 while FC's
    native output is off: then the plain /m3u, and the state says so for guide_url."""
    plain = False

    def _is_playlist(body):
        # A UTF-8 BOM before the header is still a playlist (bytes.lstrip() leaves it).
        return body.lstrip().removeprefix(b"\xef\xbb\xbf").lstrip().startswith(b"#EXTM3U")

    fetch = lambda: _get(provider, GUIDE + "/m3u", "FastChannels feed", stream=True)
    try:
        body, _ = _playlist_body(fetch, "FastChannels feed")
        if not _is_playlist(body):
            raise ProviderError("FastChannels feed is not a playlist")   # a 200 error page is feed-down too
    except ProviderError as exc:
        if not str(exc).endswith("HTTP 404"):
            raise
        plain = True
        body, _ = _playlist_body(lambda: _get(provider, "/m3u", "FastChannels feed", stream=True), "FastChannels feed")
        if not _is_playlist(body):
            raise ProviderError("FastChannels feed is not a playlist")
    entries = m3u.parse_bytes(body)["entries"]
    if pending is not None:
        pending["plain_guide"] = plain
    elif save:
        set_plain_guide(provider, plain)   # a Test (save=False) leaves state as it is, plain_guide included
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
    # A channel still in FC's review is offered like any other: coax turning it on (fcsync, when FC has it off, as it
    # does nearly all of them) or off is the review, since FC approves a channel at any explicit enable or disable.
    if channel.get("review_state") not in ("approved", "pending"):
        return "not approved"
    if not channel.get("is_active", True):
        return channel.get("disable_reason") or "inactive"
    return ""


def _catalog_drm(root, resolved):
    """The catalog "drm" block app.pvr._complete_drm reads, built from a resolved entry's raw capture, or {} when
    nothing was captured: a bridged channel without a capture then keeps its exact old entry (bridge clear URL and
    fc_tvg). The preview manifest candidate is preferred over the play address (the Task 5 probe: on directv both
    serve SAMPLE-AES anonymously; on session-bound sources neither pairs and the channel falls back to the bridge).
    A captured type is passed raw under "license_type"; app.pvr validates it against its known key systems, and
    nothing here derives one. An entry resolve() marked drm_unfetchable (its manifest did not pair
    anonymously) never gets a block, whatever else was captured: pairing is what proves the manifest
    candidate answers open, so an unpaired channel keeps its bridge-clear entry."""
    if resolved.get("drm_unfetchable"):
        return {}
    license_url = resolved.get("license_url")
    if not isinstance(license_url, str) or not license_url:
        return {}
    block = {}
    manifest = resolved.get("preview_url") or resolved.get("play_url") or ""
    if isinstance(manifest, str) and manifest:
        # The same resolution the pairing probe used: absolute as supplied, anything else
        # (root-relative or bare) joined onto the provider base — never a bare relative
        # string handed on as if it were an address.
        block["manifest_url"] = _abs_url(root, manifest)
    block["license_url"] = license_url
    kind = resolved.get("license_type")
    if isinstance(kind, str) and kind.strip():
        block["license_type"] = kind
    headers = resolved.get("license_headers") or resolved.get("custom_headers")
    if isinstance(headers, dict) and headers:
        block["license_headers"] = {str(k): str(v) for k, v in headers.items()}
    if resolved.get("manifest_kind") == "dash":
        block["manifest_kind"] = "dash"
    # Only beside FairPlay: a player would take the certificate for a Widevine service certificate.
    if str(kind or "").strip().lower() == "fairplay":
        for key in _FAIRPLAY_TEXT + ("unwrapper_params",):
            if resolved.get(key):
                block[key] = resolved[key]
    return block


def fetch_catalog(provider, save=True, pending=None):
    """{"groups", "streams"}, "source_errors" (see source_names) when FC has any, and with bridge playlists "bridged"
    (total routed) and "bridge_error" (per-tuner errors).
    save=False (a Test) leaves the state as it is."""
    if external_only(provider):
        if pending is not None:
            pending.update(bridged={}, bridge_lines={}, bridge_spare={})
        return external_catalog(provider)
    # An existing lineup uses numeric FC database IDs. Only the exact source
    # and channel ID from a previous sync can join those rows to the tuner feed.
    external = {}
    if provider.get("external_token"):
        for row in external_catalog(provider)["streams"]:
            detail = row["external"]
            key = (detail["source"], detail["channel_id"])
            if key in external:
                raise ProviderError("Duplicate FastChannels external channel ID")
            external[key] = detail
    channels = list_channels(provider)
    try:
        names, source_errors = source_names(provider)
    except ProviderError as exc:
        # Display names only: the channels are what matters, so each keeps the group it had (selected groups, event
        # tags and limits go by that name), and a new one is grouped by its own source name meanwhile.
        log.warning("FastChannels sources of provider %s failed (%s); keeping known groups and using source names for new channels", provider.get("id"), exc)
        names, source_errors = None, {}
    feed_down = False
    try:
        feed = feed_ids(provider, save=save, pending=pending)
    except ProviderError as exc:
        # Guide ids only: the channels still play, and those coax has resolved keep their own id.
        log.warning("FastChannels feed of provider %s failed (%s); unresolved channels have no guide id",
                    provider.get("id"), exc)
        feed = {}
        feed_down = True
    state = load_state(provider.get("id"))
    keys = _number_keys(channels)
    bridge, owners, guides, spare, bridge_error = _routes(provider, channels, state, keys)
    formats = {line["id"]: line.get("bridge_format", "auto") for line in _active_bridges(provider)}
    native_ids = {}
    for key, sid in keys.items():
        if sid and key in feed:
            native_ids.setdefault(sid, feed[key])
    in_use = {str(i) for i in state["in_use"]}
    root = base(provider)
    groups, streams = [], []
    for channel in channels:
        sid = str(channel.get("id"))
        resolved = state["resolved"].get(sid) or {}
        source = channel.get("source_name") or ""
        known_source, _, known_id = (resolved.get("xmltv_id") or "").partition(".")
        cid = channel.get("source_channel_id") or (known_id if known_source == source else "")
        live = external.get((source, cid))
        reason = channel_state(channel)
        missed = channel.get("missed_scrapes")   # its source's checks in a row that did not list it; it still plays
        missed = missed if type(missed) is int and missed > 0 else 0
        num, name = str(channel.get("number") or ""), channel.get("name") or ""
        bridge_tvg = guides.get(sid, "")
        if sid in bridge:
            reason = ""
        elif drm(channel) == "bridge" and formats:
            reason = "not on the DRM bridge"
        if reason and not live and sid not in in_use:
            continue
        if names is None:
            group = (catalog.find_stream(provider.get("id"), sid) or {}).get("group") or source or "FastChannels"
        else:
            group = names.get(source) or source or "FastChannels"
        if group not in groups:
            groups.append(group)
        # The shown tvg-id and fc_tvg must agree for a bridged channel: channel_fields_from_stream
        # seeds a new channel's guide hint from tvg_id, and guide_fills only replaces a hint that
        # matches the feed id fc_tvg names — a preview-resolved tvg_id beside the feed's fc_tvg
        # would seed an unreplaceable hint and the channel would never get its guide.
        if sid in bridge:
            # Feed up: the feed's id (matching fc_tvg below). Feed down: the preview-resolved
            # id remains the channel's identity here — only the guide save (fc_tvg) waits.
            catalog_guide = ((native_ids.get(sid, "") if not feed_down else "")
                             or resolved.get("xmltv_id") or bridge_tvg)
        else:
            catalog_guide = resolved.get("xmltv_id") or feed.get((num, name), "") or bridge_tvg
        play = bridge.get(sid) or resolved.get("play_url") or ""
        fmt = bridge_format(play, formats[owners[sid]]) if sid in owners else "hls"
        logo = channel.get("logo_display_url") or ""
        drm_block = _catalog_drm(root, resolved)
        streams.append({
            "stream_id": sid,
            "name": channel.get("name") or sid,
            "group": group,
            "logo": _abs_url(root, logo) if logo else logo,
            "num": str(channel.get("number") or ""),
            # Number and name both: a renumber between the two reads must not give a channel another one's guide.
            # FC's own id first: the channel's guide is FC's; the bridge's tvg-id only for one FC's feed leaves out.
            "tvg_id": catalog_guide,
            "station_id": str(channel.get("gracenote_id") or ""),
            "url": _abs_url(root, play),
            "format": fmt,
            "fc_state": reason,
            **({"fc_missed": missed} if missed else {}),
            # FC's own guide id of a bridged channel, empty while only the bridge names one: the guide fill writes
            # only this (a bridge id saved as the guide would outlive FC's feed coming back).
            # Only the feed's id is ever saved: a preview-resolved id ("<source>.<id>", built
            # from the preview's channel fields) is absent from FC's XMLTV feed when the
            # readable feed omits this channel, so saving it would name no programme source
            # coax holds and poison the guide for good. While the feed itself is unreadable
            # it is withheld too — absent and down look alike there. The preview id remains
            # the channel's tvg_id identity above; it just never becomes the saved guide.
            **({"fc_tvg": native_ids.get(sid, "")}
               if sid in bridge else {}),
            # The bridge's own tvg-id for this channel: a channel created from this stream
            # before fc_tvg existed (or while the feed was down) carries it as its guide
            # hint — guide_ids names it as a replaceable own-hint so the fill can repair it.
            **({"bridge_tvg": bridge_tvg} if sid in bridge and bridge_tvg else {}),
            **({"external": live} if live else {}),
            **({"drm": drm_block} if drm_block and not provider.get("external_token") else {}),
        })
    pid = str(provider.get("id"))
    if pending is not None:
        pending.update(bridged=bridge, bridge_lines=owners, bridge_spare=spare)
    elif save:
        publish_routes(pid, {"bridged": bridge, "bridge_lines": owners, "bridge_spare": spare})
    result = {"groups": groups, "streams": streams}
    if source_errors:
        result["source_errors"] = source_errors
    if formats:
        result.update(bridged=len(bridge), bridge_error=bridge_error)
    return result


def _preview_text(data, channel, keys):
    """The first non-empty string under any of `keys` in the preview's channel, then the preview itself."""
    for obj in (channel, data):
        for key in keys:
            value = obj.get(key)
            if isinstance(value, str) and value.strip():
                return value
    return ""


# Tri-state outcomes of _manifest_paired: PAIRED (the manifest answers anonymously as a DRM playlist, so the
# capture is usable), UNFETCHABLE (a definite answer says the manifest does not pair: an auth refusal or a missing
# playlist, or the playlist itself read clear/empty/not-a-playlist -- retrying cannot change that, so the caller
# records it durably as drm_unfetchable) and TRANSIENT (the check itself could not complete -- timeout, connection
# failure, a retryable status, a deadline or a body-read failure: no answer was reached, so the caller must LEAVE
# THE ENTRY UNCAPTURED, never drm_unfetchable, and the next reconcile pass retries; fcsync._captured reads that
# uncaptured entry as not-yet-captured and its per-run budget (BRIDGED_RESOLVE_PER_RUN) still bounds the retries).
_PAIRED, _UNFETCHABLE, _TRANSIENT = "paired", "unfetchable", "transient"
# Statuses whose answer is definite: the manifest was addressed and refused or not found. Always definite-invalid,
# never retryable through this check.
_DEFINITE_STATUSES = frozenset({401, 403, 404})
_HTTP_STATUS_RE = re.compile(r"HTTP (\d{3})")
# What AVPlayer needs beside the license address, as the preview names it ("unwrapper_params" too, a dict).
_FAIRPLAY_TEXT = ("server_certificate", "server_certificate_url", "content_id", "req_data", "wrapper", "unwrapper")
_HLS_KEY_RE = re.compile(r"^#EXT-X-(?:SESSION-)?KEY:(.+)$", re.IGNORECASE)
_HLS_ATTR_RE = re.compile(r"([A-Z0-9-]+)=(\"[^\"]*\"|[^,]+)", re.IGNORECASE)
_HLS_DRM_METHODS = frozenset({"SAMPLE-AES", "SAMPLE-AES-CTR", "SAMPLE-AES-CENC"})
_WIDEVINE_UUID = "edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"
_PLAYREADY_UUID = "9a04f079-9840-4286-ab92-e65be0885f95"
_CLEARKEY_UUID = "1077efec-c0b2-4d02-ace3-3c1e52e2fb4b"


def _paired_status(manifest_outcome):
    """The HTTP status an outcome came from, when the transport error names one (net.get reports 'HTTP 404' inline
    and 'failed after N attempts: HTTP 503' on exhaustion; read_body's errors carry no status)."""
    found = _HTTP_STATUS_RE.findall(str(manifest_outcome))
    return int(found[-1]) if found else None


def _hls_attrs(text):
    attrs = {}
    for key, raw in _HLS_ATTR_RE.findall(text):
        value = raw.strip()
        if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
            value = value[1:-1]
        attrs[key.upper()] = value
    return attrs


def _drm_type_from_keyformat(keyformat, uri):
    low = (keyformat or "").lower()
    if "widevine" in low or _WIDEVINE_UUID in low:
        return "widevine"
    if "fairplay" in low or "apple" in low or "com.apple.streamingkeydelivery" in low:
        return "fairplay"
    if "playready" in low or "microsoft" in low or _PLAYREADY_UUID in low:
        return "playready"
    if "clearkey" in low:
        return "clearkey"
    if (uri or "").lower().startswith("skd://"):
        return "fairplay"
    return ""


def _inspect_manifest_text(text):
    """What one manifest body says about DRM: kind, key systems and HLS variant paths."""
    stripped = text.lstrip()
    kind = "dash" if "<MPD" in text[:2000] else "hls"
    types = set()
    variants = []
    if kind == "dash":
        low = text.lower()
        if _WIDEVINE_UUID in low or "widevine" in low:
            types.add("widevine")
        if _PLAYREADY_UUID in low or "playready" in low:
            types.add("playready")
        if _CLEARKEY_UUID in low or "clearkey" in low:
            types.add("clearkey")
        return kind, types, variants
    expect_variant = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.upper().startswith("#EXT-X-STREAM-INF"):
            expect_variant = True
            continue
        if expect_variant:
            if line.startswith("#"):
                continue
            variants.append(line)
            expect_variant = False
            continue
        match = _HLS_KEY_RE.match(line)
        if not match:
            continue
        attrs = _hls_attrs(match.group(1))
        method = (attrs.get("METHOD") or "").upper()
        uri = attrs.get("URI") or ""
        keyformat = attrs.get("KEYFORMAT") or ""
        if not method or method == "NONE":
            continue
        if keyformat.lower() == "identity" or method == "AES-128":
            continue
        found = _drm_type_from_keyformat(keyformat, uri)
        if found:
            types.add(found)
        elif method in _HLS_DRM_METHODS:
            types.add("unknown")
    if not stripped.startswith("#EXTM3U"):
        return kind, set(), variants   # not a playlist
    return kind, types, variants


def _read_manifest(provider, absolute, end, label, cookies=None, limit=DRM_PAIR_CAP, optional=False):
    """One bounded manifest read: (text, final_url, outcome error or None). cookies is a jar that is sent, and that
    takes the cookies the answer and its redirects set."""
    try:
        # sensitive_url: a manifest and a variant carry signed credentials in their path or query, so a
        # retry warning names the exception and not the URL.
        resp = get(absolute, provider, label=label, deadline=end, stream=True, sensitive_url=True, cookies=cookies)
    except ProviderError as exc:
        status = _paired_status(exc)
        # net.get already retries RETRY_STATUSES internally; a ProviderError still naming one means every
        # attempt came back that way (or the deadline cut the retries short) -- either way no definite answer
        # was reached, so it stays transient and the next reconcile pass tries again.
        if status in _DEFINITE_STATUSES:
            return None, None, _UNFETCHABLE
        if status is not None and status not in RETRY_STATUSES:
            return None, None, _UNFETCHABLE     # a non-retryable status net.get refuses at once (e.g. 410)
        return None, None, _TRANSIENT
    if cookies is not None:
        for answer in list(getattr(resp, "history", None) or []) + [resp]:
            # Header by header, not jar to jar, so a later response's deletion removes the cookie.
            requests.cookies.extract_cookies_to_jar(cookies, answer.request, answer.raw)
    try:
        body = read_body(resp, end, label, limit)
        final_url = getattr(resp, "url", None) or absolute
    except ResponseTooLarge:
        # A larger optional variant won't fit on an hourly retry. Preserve the normal pairing policy otherwise.
        return None, None, _UNFETCHABLE if optional else _TRANSIENT
    except (ProviderError, requests.RequestException):
        return None, None, _TRANSIENT
    finally:
        resp.close()
    return body.decode("utf-8", "ignore"), final_url, None


def _keep_history(fresh, prior, captured, tune=False):
    """Carry a matching preview's depth and original timestamp. A tune without a depth keeps the pending retry."""
    if (fresh and "rewind_seconds" not in fresh
            and (fresh.get("preview_url") or fresh.get("play_url")) == (prior.get("preview_url") or prior.get("play_url"))
            and _key_system(fresh) == _key_system(prior)):
        measured = _stamp(prior.get("rewind_at", captured))
        if "rewind_seconds" in prior and measured > time.time() - PREVIEW_HISTORY_FOR:
            fresh["rewind_seconds"] = prior["rewind_seconds"]
            fresh["rewind_at"] = measured
        if tune:
            if "rewind_retry_at" in prior:
                fresh["rewind_retry_at"] = prior["rewind_retry_at"]
            elif "rewind_seconds" in fresh:
                fresh.pop("rewind_retry_at", None)


def _preview_history(fields, text, kind, read_at):
    """Use the manifest already read during pairing, including direct Widevine streams the relay never sees."""
    seconds = dash_history(text) if kind == "dash" else rewind.hls_history(text)
    if seconds is not None:
        early = kind == "hls" and rewind.hls_starts_in_past(text)
        fields["rewind_seconds"] = rewind.guide_depth(seconds, early)
        if not early and rewind.KEEPS - 15 <= seconds < rewind.KEEPS:
            # Resolve compares with the latest channel measurements under the state lock.
            fields["_near_threshold"] = int(seconds)
        fields["rewind_at"] = read_at


def _recent_variant(prior, fields, url, types, now):
    """Only an optional media read can be skipped. Always check the master's key system first."""
    if not prior or not types or not fields.get("xmltv_id") or prior.get("xmltv_id") != fields["xmltv_id"]:
        return False
    system = _key_system(prior)
    if system not in types or (_key_system(fields) or system) != system:
        return False
    if url != (prior.get("preview_url") or prior.get("play_url")) or prior.get("manifest_kind") == "dash":
        return False
    retry = _stamp(prior.get("rewind_retry_at"))
    if retry:
        return retry > now
    return (_depth(prior.get("rewind_seconds")) is not None
            and 0 <= now - _stamp(prior.get("rewind_at")) < HISTORY_RETRY)


def _manifest_paired(provider, url, deadline, fields, sync_entry=None):
    """Inspect a DRM manifest candidate with bounded anonymous reads. Returns (outcome, types, kind, own): outcome is
    _PAIRED / _UNFETCHABLE / _TRANSIENT; types is the set of DRM key systems the playlist/MPD carries; kind is
    "hls" or "dash"; own is True when FC serves the manifest itself instead of redirecting to the source. HLS
    masters are followed to their first variant so keys in media playlists are seen, with the cookies the master set, as
    a player keeps them (Fubo's CDN names its access token in one and refuses a variant without it). A
    definite non-DRM answer (HTTP 401/403/404, a clear playlist, an empty or non-playlist body) is _UNFETCHABLE.
    A transport failure is _TRANSIENT so the next reconcile retries. A session key proves pairing on its own.
    In that case a tune skips the variant. Sync records its depth or transient retry time in fields. Never raises."""
    if not url:
        return _UNFETCHABLE, set(), "hls", False
    end = time.monotonic() + DRM_PAIR_DEADLINE
    if deadline is not None:
        end = min(end, deadline)
    absolute = _abs_url(base(provider), url)
    cookies = requests.cookies.RequestsCookieJar()
    limit = SYNC_MANIFEST_CAP if deadline is None else DRM_PAIR_CAP
    text, final_url, error = _read_manifest(provider, absolute, end, "FastChannels DRM manifest check", cookies, limit)
    read_at = time.time()
    if error:
        return error, set(), "hls", False
    own = http_origin(urlsplit(final_url)) == http_origin(urlsplit(base(provider)))
    kind, types, variants = _inspect_manifest_text(text)
    if kind == "dash":
        if types:
            _preview_history(fields, text, kind, read_at)
        return (_PAIRED if types else _UNFETCHABLE), types, "dash", own
    media = text
    if variants and types and deadline is not None:
        # A first tune proves pairing but leaves the optional read for the next sync, including bridged channels.
        fields["rewind_retry_at"] = read_at
    elif variants and _recent_variant(sync_entry, fields, url, types, read_at):
        if "rewind_retry_at" in sync_entry:
            fields["rewind_retry_at"] = sync_entry["rewind_retry_at"]
    elif variants:
        variant_url = urljoin(final_url or absolute, variants[0])
        vtext, _vfinal, verror = _read_manifest(provider, variant_url, end, "FastChannels DRM variant check",
                                                cookies, limit, optional=bool(types))
        read_at = time.time()
        if verror:
            # A session key on the master still proves pairing even when the optional depth is unknown.
            if types and text.lstrip().startswith("#EXTM3U"):
                # A definite failure or oversized playlist waits for the regular capture interval.
                delay = HISTORY_RETRY if verror == _TRANSIENT else WIDEVINE_FOR
                fields["rewind_retry_at"] = time.time() + delay
                return _PAIRED, types, "hls", own
            return verror, set(), "hls", False
        # A session key already proved the system. Optional duration reads cannot change the handoff.
        if not types:
            _vkind, types, _vvariants = _inspect_manifest_text(vtext)
        media = text + "\n" + vtext
    if not text.lstrip().startswith("#EXTM3U"):
        return _UNFETCHABLE, set(), "hls", False
    if types:
        _preview_history(fields, media, kind, read_at)
    return (_PAIRED if types else _UNFETCHABLE), types, "hls", own


def has_fairplay(entry):
    """Whether a resolved entry has FairPlay's fields: FC names a certificate only for a FairPlay stream."""
    return bool(entry.get("server_certificate") or entry.get("server_certificate_url"))


def history_retry_due(entry, now=None):
    """A failed optional variant should not wait for the full license capture TTL."""
    retry = _stamp(entry.get("rewind_retry_at"))
    return bool(retry and retry <= (time.time() if now is None else now))


def widevine_known(entry, now=None):
    """Whether what FC said about the Widevine stream beside this entry's FairPlay one still counts."""
    companion = entry.get("widevine", {})
    if not isinstance(companion, dict):
        return False
    at = entry.get("widevine_at")
    lasts = WIDEVINE_FOR if entry.get("widevine") else NO_WIDEVINE_FOR
    return isinstance(at, (int, float)) and 0 <= (time.time() if now is None else now) - at < lasts


def _license_fields(data, channel):
    """A preview's license address and the headers that go with it."""
    out = {"license_url": _preview_text(data, channel, ("license_url",))}
    for key in ("license_headers", "custom_headers"):
        headers = channel.get(key) if isinstance(channel.get(key), dict) else data.get(key)
        if isinstance(headers, dict) and headers:
            out[key] = {str(k): str(v) for k, v in headers.items()}
    return out


def _widevine_beside(provider, path):
    """The Widevine stream of a source that also has FairPlay: fairplay=1 puts FairPlay's manifest and license in the
    place of Widevine's, so FC is asked again without it. {} when there is none, None when no answer was reached."""
    try:
        data = _get_json(provider, path, "FastChannels preview", params={"detect": 0},
                         deadline=time.monotonic() + DRM_PAIR_DEADLINE)
    except ProviderError as exc:
        return {} if _paired_status(exc) in _DEFINITE_STATUSES else None
    if not isinstance(data, dict):
        return None
    channel = data.get("channel") if isinstance(data.get("channel"), dict) else {}
    manifest = data.get("preview_url")   # never play_url: that can be a bridge, which would start a play
    kind = _preview_text(data, channel, ("license_type", "drm_type", "type")).strip().lower()
    fields = _license_fields(data, channel)
    if not isinstance(manifest, str) or not manifest or not fields["license_url"] or kind not in ("", "widevine"):
        return {}
    paired, types, manifest_kind, own = _manifest_paired(provider, manifest, None, fields)
    if paired == _TRANSIENT:
        return None
    if paired != _PAIRED or "widevine" not in types:
        return {}
    # The companion preview can open a provider session. Retry optional depth with the next weekly pairing.
    fields.pop("rewind_retry_at", None)
    fields.update(preview_url=manifest, license_type="widevine")
    if manifest_kind == "dash":
        fields["manifest_kind"] = "dash"
    if own:
        fields["manifest_own"] = True
    return fields


def resolve(provider, fc_id, deadline=None, gen=None, sync_entry=None):
    """Ask FC for a channel's play address and XMLTV id, and keep them in the state (not when gen, a resets() count
    from before, moved: the address is the old server's)."""
    if external_only(provider):
        raise ProviderError("External tuner streams need a DRM player")
    fc_id = str(fc_id)
    try:
        _path = "/api/channels/%s/preview" % quote(fc_id, safe="")
    except UnicodeError:
        raise ProviderError("FastChannels channel id cannot be encoded") from None
    data = _get_json(provider, _path, "FastChannels preview",
                     params={"detect": 0, "fairplay": 1}, deadline=deadline)
    _down.pop(str(provider.get("id")), None)
    play = data.get("play_url") if isinstance(data, dict) else ""
    if not isinstance(play, str) or not play:
        raise NoPlayUrl("FastChannels gave no play address for channel %s" % fc_id)
    channel = data.get("channel") if isinstance(data.get("channel"), dict) else {}
    source, source_id = channel.get("source_name") or "", channel.get("source_channel_id") or ""
    entry = {"play_url": play, "xmltv_id": "%s.%s" % (source, source_id) if source and source_id else ""}
    # Kodi handoff capture: the preview's manifest candidate as stored, its license URL, any type-ish field the
    # preview carries, and license/custom headers. When the preview carries no type, the manifest is inspected
    # anonymously (HLS master -> first variant, or DASH MPD) and Widevine is derived only when the manifest's key
    # system is Widevine, FairPlay only when it is FairPlay and the preview names a certificate (without one the
    # license_url is FC's Widevine proxy); app.pvr only emits complete DRM data. A license_url costs one bounded
    # manifest check with at most one variant to establish pairing (see _manifest_paired). fairplay=1 asks for the FairPlay fields.
    preview_url = data.get("preview_url") if isinstance(data, dict) else ""
    if isinstance(preview_url, str) and preview_url:
        entry["preview_url"] = preview_url
    license_url = _preview_text(data, channel, ("license_url",))
    outcome = None   # no pairing probe ran (no license_url): the fields just read are fresh, stamped below
    fairplay, beside = False, {}
    if license_url:
        entry.update(_license_fields(data, channel))
        kind = _preview_text(data, channel, ("license_type", "drm_type", "type")).strip().lower()
        if kind:
            entry["license_type"] = kind
        for key in _FAIRPLAY_TEXT:
            value = _preview_text(data, channel, (key,))
            if value:
                entry[key] = value
        params = channel.get("unwrapper_params")
        if not isinstance(params, dict):
            params = data.get("unwrapper_params")
        if isinstance(params, dict) and params:
            entry["unwrapper_params"] = {str(k): str(v) for k, v in params.items()}
        fairplay = has_fairplay(entry)
        # Asked whatever FairPlay's own check says: FC names it for channels that have none. A tune (it has a deadline)
        # does not wait for this: fcsync asks.
        if fairplay and deadline is None:
            with state_lock(provider.get("id")):
                prior = load_state(provider.get("id"))["resolved"].get(fc_id) or {}
            if entry.get("xmltv_id") != prior.get("xmltv_id") or not widevine_known(prior):
                widevine = _widevine_beside(provider, _path)
                if widevine is not None:
                    beside = {"widevine": widevine, "widevine_at": time.time()}
        paired, types, manifest_kind, own = _manifest_paired(
            provider, entry.get("preview_url") or play, deadline, entry, sync_entry)
        outcome = paired
        if manifest_kind == "dash" and paired == _PAIRED:
            entry["manifest_kind"] = "dash"
        if own and paired == _PAIRED:
            entry["manifest_own"] = True
        if paired == _PAIRED and not kind:
            if "widevine" in types:
                entry["license_type"] = "widevine"
            elif "fairplay" in types and (entry.get("server_certificate") or entry.get("server_certificate_url")):
                entry["license_type"] = "fairplay"
        if outcome == _TRANSIENT:
            # No answer was reached (timeout/connection/5xx/deadline). The fresh
            # play_url/xmltv_id always stand. An earlier capture is kept only when it was
            # proved against the same manifest candidate this resolve just probed (the
            # preview_url, or the play address when there is none): manifest and license
            # stay together, so the catalog keeps emitting a working handoff instead of
            # losing it to one flaky read. When the candidate moved, the earlier license
            # was proved against a different manifest — drop it (the entry is UNCAPTURED:
            # play address and XMLTV id only), so
            # fcsync's _captured() reads it as not-yet-captured and the next reconcile
            # retries the pairing (bounded by BRIDGED_RESOLVE_PER_RUN) instead of handing
            # Kodi a stale license beside the new manifest indefinitely.
            log.info("FastChannels channel %s: its DRM manifest check did not complete (transient); "
                     "keeping only a capture proved against the same manifest, if any "
                     "(the bridge still plays it)", fc_id)
            with state_lock(provider.get("id")):
                prior = load_state(provider.get("id"))["resolved"].get(fc_id) or {}
            fresh_manifest = entry.get("preview_url") or entry["play_url"]
            prior_manifest = prior.get("preview_url") or prior.get("play_url")
            fresh = entry
            entry = {"play_url": entry["play_url"], "xmltv_id": entry["xmltv_id"]}
            # Proven = the prior entry actually carries a paired license (not merely a
            # preview candidate): a never-paired prior proves nothing, so merging fresh
            # fields into it would manufacture a durable capture nobody proved.
            prior_proven = bool(prior.get("license_url")) and not prior.get("drm_unfetchable")
            if prior_proven and fresh_manifest == prior_manifest and fresh.get("xmltv_id") == prior.get("xmltv_id"):
                if fresh.get("license_url") and fresh["license_url"] != prior.get("license_url"):
                    # Rotated license on the same manifest: neither set is kept. The prior
                    # license was proved against the old license URL, and the fresh one is
                    # unverified (this probe never landed) — promoting either would mark an
                    # unproved pair captured. The entry stays uncaptured and retries.
                    pass
                else:
                    # Same manifest, same (or no fresh) license: keep the proved set, the
                    # fresh preview's own fields winning where it carries them.
                    for key in ("preview_url", "license_url", "license_type", "license_headers",
                                "custom_headers", "drm_unfetchable", "manifest_kind", "manifest_own",
                                "unwrapper_params", "rewind_seconds", "rewind_at", "rewind_retry_at") + _FAIRPLAY_TEXT:
                        if key in fresh:
                            entry[key] = fresh[key]
                        elif key in prior:
                            entry[key] = prior[key]
                    if isinstance(prior.get("captured_at"), (int, float)):
                        entry["captured_at"] = prior["captured_at"]   # kept capture, kept age: fcsync refreshes it when stale
            # Otherwise the fresh preview candidate goes too: a bare preview_url counts as
            # captured, and keeping an unverified one would stop the retry.
        elif outcome == _UNFETCHABLE:
            entry["drm_unfetchable"] = True
            log.info("FastChannels channel %s: its DRM manifest did not answer anonymously as a DRM playlist; "
                     "no Kodi DRM handoff for it (the bridge still plays it)", fc_id)
    if outcome != _TRANSIENT:
        entry["captured_at"] = time.time()   # a definite outcome now: fcsync re-resolves once it ages out
    near = entry.pop("_near_threshold", None)
    companion_near = (beside.get("widevine") or {}).pop("_near_threshold", None)
    with state_lock(provider.get("id")):
        if gen is not None and gen != resets(provider.get("id")):
            return entry
        state = load_state(provider.get("id"))
        prior = state["resolved"].get(fc_id) or {}
        same_channel = entry.get("xmltv_id") == prior.get("xmltv_id")
        if fairplay or has_fairplay(entry):   # not asked: what is stored now, a sync may have asked meanwhile
            if beside:
                entry.update(beside)
            elif same_channel:
                entry.update({key: prior[key] for key in ("widevine", "widevine_at") if key in prior})
        if same_channel:
            system = _key_system(entry)
            if near is not None and system in ("widevine", "fairplay"):
                entry["rewind_seconds"] = playback_depth(state, provider, prior, system, near, False)
            if companion_near is not None:
                entry["widevine"]["rewind_seconds"] = playback_depth(state, provider, prior, "widevine", companion_near, False)
            if outcome == _PAIRED:
                _keep_history(entry, prior, prior.get("captured_at"), tune=deadline is not None)
            if beside:
                _keep_history(entry["widevine"], prior.get("widevine") or {}, prior.get("widevine_at"))
        # A concurrent tune may have stored a different preview since sync chose to reuse this one.
        if outcome == _PAIRED and sync_entry and entry.get("xmltv_id") == sync_entry.get("xmltv_id"):
            _keep_history(entry, sync_entry, sync_entry.get("captured_at"))
        state["resolved"][fc_id] = entry
        save_state(provider.get("id"), state)
    return entry


def stream_url(provider, stream_id, line=None):
    """The playable address of one channel on one line; resolves it first when coax has not yet (briefly, see
    TUNE_DEADLINE). A bridged channel plays only on its assigned tuner (line_serves)."""
    if external_only(provider):
        raise ProviderError("External tuner streams need a DRM player")
    routes = bridged(provider)
    if line is not None and not _serves(routes, line, str(stream_id)):
        raise ProviderError("FastChannels channel %s does not play on line %s" % (stream_id, line.get("id")))
    if str(stream_id) in routes:
        return routes[str(stream_id)]
    entry = load_state(provider.get("id"))["resolved"].get(str(stream_id)) or {}
    play = entry.get("play_url")
    if not play:
        pid = str(provider.get("id"))
        if _down.get(pid, 0) > time.monotonic():
            raise ProviderError("FastChannels did not answer a moment ago; channel %s has no play address yet"
                                % stream_id)
        try:
            play = resolve(provider, stream_id, deadline=time.monotonic() + TUNE_DEADLINE,
                           gen=resets(pid))["play_url"]
        except NoPlayUrl:
            raise
        except ProviderError as exc:
            # Missing or invalid channels are local failures. Back off for auth errors, throttling and outages.
            if _paired_status(exc) not in (400, 404, 410, 422):
                _down[pid] = time.monotonic() + DOWN_FOR
            raise
    return _abs_url(base(provider), play)


def test_connection(provider):
    try:
        catalog_ = fetch_catalog(provider, save=False)
    except ProviderError as exc:
        return {"ok": False, "error": str(exc)}
    result = {"ok": True, "streams": len(catalog_["streams"])}
    if catalog_.get("bridge_error"):
        result.update(ok=False, error="FastChannels answered, but a DRM bridge did not: " + catalog_["bridge_error"])
    elif "bridged" in catalog_:
        result["bridged"] = catalog_["bridged"]
    return result
