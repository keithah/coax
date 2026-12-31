"""HTTP server: tuner streams, M3U/XMLTV output, the engine's internal API, the JSON API and the web UI.

Stdlib only (http.server.ThreadingHTTPServer). Other coax modules are imported lazily so the server keeps running,
with a clear error on the affected routes, if one of them fails to import.

See AGENTS.md for an overview of the routes.
"""

import collections
import contextlib
import copy
import datetime
import email.utils
import gzip
import hmac
import importlib
import inspect
import ipaddress
import json
import select
import socket
import ssl
import sys
import logging
import math
import os
import posixpath
import re
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import zoneinfo
from xml.etree import ElementTree
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from app import access as accessmod
from app import audit
from app import auth as authmod
from app import clientapi
from app import config as configmod
from app import drmrelay
from app import invites as invitesmod
from app import adbreaks, captionlog, playing
from app.providers import fcsources
from app import ondemand
from app import renditions
from app import viewers
from app.recordings import hls, recorder
from app.recordings.store import Store

log = logging.getLogger("coax.server")

WEB_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")
# Played instead of a channel when every line its streams could use is taken (Channels DVR may tune more channels
# than the providers allow): 10 s of a still screen saying "We've reached our stream limit", with silent audio.
# 1920x1080 H.264 at 30 fps, a keyframe each second, AAC stereo, made once with ffmpeg from a rendered PNG.
STREAM_LIMIT_CLIP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets", "stream-limit.ts")
STREAM_LIMIT_SECONDS = 10.0
MAX_BODY = 16 * 1024 * 1024
# Channels DVR monitor images (logos, artwork, previews), fetched by coax so the browser never gets a DVR address.
ART_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")   # never SVG: it can carry script
ART_MAX = 2 * 1024 * 1024
ART_TTL = 600
ART_CACHE_BYTES = 32 * 1024 * 1024
ART_CHANNEL = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,31}$")
JOB_KEYS = ("id", "state", "done", "total", "phase", "ids", "started", "finished", "error")
STREAM_CHUNK_TIMEOUT = 60
LIMITED_SEND_BUFFER = 256 * 1024   # of a stream with a quality limit: 10 Mbps at a round trip of 200 ms
# Socket timeout for ordinary requests, so a client trickling a body (or stalling mid-headers) cannot hold a
# handler thread forever: ThreadingHTTPServer spawns a thread per connection. Streaming handlers raise it via
# _stream_socket(). (The timeout bounds client-socket reads and writes only; a handler working on
# another connection, like provider Test's download, is governed by that operation's own deadlines.)
REQUEST_TIMEOUT = 30
# How fast Channels DVR takes titles in, measured on a real server during a 130,000-title import: movies about 125 a
# minute into an empty library, slowing in step with the movie library to about 60 a minute at 92,000 movies (every
# movie is in Channels DVR's one "movies" group); episodes a steady 145 a minute. For the Add all time estimate.
ONDEMAND_PACE = {"movies_first": 95, "movies_slow": 45, "movies_slow_at": 92000, "episodes": 110}
DISCONNECT_ERRORS = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)
LOCAL_ADDRESSES = ("127.0.0.1", "::1", "::ffff:127.0.0.1")
HTTPS_PORT = 7782    # the same app over TLS for the home network, while Settings > Access has a secure address
TUNNEL_PORT = 7781   # cloudflared only; never published. Every request here must sign in, but for OPEN_PATHS and OPEN_PREFIXES
# What a request from outside the home network may reach without signing in: the sign-in page and what it loads, and
# static files the owner put into the data folder's tv folder (_serve_page).
OPEN_PATHS = ("/healthz", "/logo", "/login.html", "/login.js", "/app.css", "/api/auth/login", "/api/auth/me", "/api/auth/logout",
              "/client/v1/server", "/client/v1/login", "/client/v1/link/start", "/client/v1/link/poll", "/tv", "/tv/",
              "/invite.html", "/invite.js", "/api/invite/look", "/api/invite/code",
              "/api/invite/accept")
# "/tv/" is in both: normpath drops the slash, so the folder's own address never begins with its prefix.
OPEN_PREFIXES = ("/brand/", "/vendor/fonts/", "/tv/")
# What Channels DVR, players and coax's own engines read: at home never a sign-in, whatever Settings > Access says.
MACHINE_PREFIXES = ("/internal/", "/stream/", "/output/", "/livetv/", "/vod/", "/hdhr/")
# Xtream Codes routes carry their own login (an IPTV app sends no cookie); their handlers check it.
XC_PATHS = ("/player_api.php", "/get.php", "/xmltv.php")
HDHR_ROOT = r"/(discover\.json|lineup\.json|lineup_status\.json|device\.xml)"   # the first lineup, typed without a path
XC_LIVE = r"/live/([^/]{1,200})/([^/]{1,200})/(\d+)(?:\.ts)?"
DRM_LICENSE = r"/client/v1/drm/([0-9]{1,10})/(fairplay|widevine)/license"   # a player's raw key request, no change
RECORDING_POSITION = r"/client/v1/recordings/([0-9a-f]{32})/position"   # an app sends it every few seconds, no change
RECORDING_LICENSE = r"/client/v1/recordings/([0-9a-f]{32})/(fairplay|widevine)/license"   # as DRM_LICENSE
KEY_REQUEST = DRM_LICENSE + "|" + RECORDING_LICENSE
NOTE_MARKS = r"/(?:client/v1|api)/notifications/(?:read|clear|[0-9]+/dismiss)"   # one viewer's own marks, no change to log
RECORD_AHEAD = 12 * 3600   # how far ahead a recording can end
MESSAGE_MAX = 280          # characters of an admin's message
# Where a media token (t=) counts, each form in full: "/stream/x/../../index.html" is the web UI.
MEDIA_PATH = r"/stream/([A-Za-z0-9-]+)(?:\.ts|\.m3u8|/variant\.m3u8|/seg/\d+\.ts|/live\.m3u8|/live/\d+\.ts|/init\.mp4|/media/" + renditions.NAME + ")"
RECORDING_MASTER = r"/client/v1/recordings/([0-9a-f]{32})/(fairplay|widevine)/master\.m3u8"
RECORDING_TRACK = r"/client/v1/recordings/([0-9a-f]{32})/(fairplay|widevine)/([av][0-9]+)\.m3u8"
RECORDING_FILE = r"/client/v1/recordings/([0-9a-f]{32})/files/([^/]+)"
DRM_MPD = r"/client/v1/drm/([0-9]{1,10})/widevine/manifest\.mpd"   # takes a t= too, minted for "drm/<uid>"
DRM_WARP = r"/client/v1/drm/([0-9]{1,10})/(fairplay|widevine)/(warp|live)/(" + renditions.NAME + ")"   # the same t=
DRM_WARP_UNDER = r"/client/v1/drm/([0-9]{1,10})/(widevine)/(warp)/([0-9a-f]{32}\.dir)/(.+)"   # a DASH template's files; the same t=
# Audited as their own events, not as changes.
AUTH_EVENTS = ("/api/auth/login", "/api/auth/logout", "/client/v1/login", "/client/v1/logout",
               "/client/v1/link/start", "/client/v1/link/poll", "/client/v1/link/approve",
               "/api/invite/look", "/api/invite/code", "/api/invite/accept")
INVITE_ENDED = "This invite has ended or was already used."
DEFAULT_PORTS = {"http": 80, "https": 443}
NUMBER_INDEX_WAIT = 5  # seconds to wait for a cold station index before asking the user to retry
# Local suffixes and Tailscale device names accepted by _home_host.
HOME_SUFFIXES = (".local", ".lan", ".home", ".internal", ".home.arpa", ".localdomain", ".ts.net")

MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".map": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
    ".txt": "text/plain; charset=utf-8",
    ".md": "text/plain; charset=utf-8",
    ".wasm": "application/wasm",
}


def _expiry(value):
    """A cached plan expiry as Unix seconds, or None: a catalog an older build stored can hold a sentinel (1) or
    milliseconds."""
    from app.providers import xtream
    return xtream.expiry(value)


class ApiError(Exception):
    def __init__(self, status, message, data=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.data = data or {}     # extra fields for the JSON error body (a 409's details)


def bad_request(message):
    return ApiError(400, message)


def not_found(message="not found"):
    return ApiError(404, message)


class _NoChange(Exception):
    """Raised inside a ConfigStore.update mutate that decided nothing applies: the store then writes
    nothing and notifies nobody (it only writes after mutate returns)."""


class CatalogChanged(ApiError):
    """A provider's catalog was refreshed while a change that read it waited for the config lock."""
    def __init__(self):
        super().__init__(409, "the provider's catalog was just refreshed: try again")


def address_toward(ip):
    """The local address a connection to ip would leave from; "" when there is none. A UDP connect sends nothing."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect((ip, 9))
            return probe.getsockname()[0]
    except OSError:
        return ""


def lazy(module_name):
    """Import a coax module on first use. Raises ApiError 503 when it is missing or broken."""
    try:
        return importlib.import_module(module_name)
    except Exception as exc:  # noqa: BLE001 - any import failure becomes a clear 503
        log.error("module %s is not available: %s", module_name, exc)
        raise ApiError(503, "%s is not available: %s" % (module_name, exc))


def call_flexible(func, *args, **kwargs):
    """Call func passing only the keyword arguments its signature accepts."""
    try:
        params = inspect.signature(func).parameters
    except (TypeError, ValueError):
        return func(*args, **kwargs)
    if any(p.kind == p.VAR_KEYWORD for p in params.values()):
        return func(*args, **kwargs)
    return func(*args, **{k: v for k, v in kwargs.items() if k in params})


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ---------------------------------------------------------------- log ring buffer

class RingLogHandler(logging.Handler):
    """Keeps the last N formatted log records in memory for the Status page."""

    def __init__(self, capacity=2000):
        super().__init__()
        self.records = collections.deque(maxlen=capacity)
        self.seq = 0
        self._ring_lock = threading.Lock()

    def emit(self, record):
        try:
            message = record.getMessage()
            if record.exc_info:
                message += "\n" + logging.Formatter().formatException(record.exc_info)
            elif record.exc_text:
                message += "\n" + record.exc_text
            entry = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(record.created))
                + ".%03d" % int(record.msecs),
                "level": record.levelname,
                "name": record.name,
                "msg": message,
            }
            with self._ring_lock:
                self.seq += 1
                entry["seq"] = self.seq
                self.records.append(entry)
        except Exception:  # noqa: BLE001 - logging must never raise
            self.handleError(record)

    def tail(self, since=0, limit=500):
        with self._ring_lock:
            items = [r for r in self.records if r["seq"] > since]
            last = self.seq
        if limit and len(items) > limit:
            items = items[-limit:]
        return {"lines": items, "last_seq": last}


LOG_BUFFER = RingLogHandler(10000)


# ---------------------------------------------------------------- catalog cache

class CatalogCache:
    """Keeps parsed provider catalogs in memory, reloading when the cache file changes."""

    def __init__(self, data_dir):
        self.data_dir = data_dir
        self._lock = threading.Lock()
        self._entries = {}

    def _path(self, provider_id):
        return os.path.join(self.data_dir, "cache", "catalog-%s.json" % provider_id)

    def invalidate(self, provider_id=None):
        with self._lock:
            if provider_id is None:
                self._entries.clear()
            else:
                self._entries.pop(provider_id, None)

    def stamp(self, provider_id):
        """The catalog file's stamp, kept in an entry as "stamp": a cheap check that a loaded entry is still current."""
        try:
            return os.stat(self._path(provider_id)).st_mtime_ns
        except OSError:
            return None

    def get(self, provider_id):
        """Return an entry dict {catalog, by_id, group_counts} or None when there is no catalog yet."""
        stamp = self.stamp(provider_id)
        with self._lock:
            entry = self._entries.get(provider_id)
            if entry and (entry["stamp"] == stamp if stamp is not None else time.time() - entry["at"] < 5):
                return entry
        try:
            catalog = lazy("app.providers.catalog").load(provider_id)
        except ApiError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("could not load catalog for %s: %s", provider_id, exc)
            catalog = None
        if not catalog:
            return None
        streams = catalog.get("streams") or []
        by_id = {}
        group_counts = collections.Counter()
        for stream in streams:
            by_id[str(stream.get("stream_id"))] = stream
            group_counts[stream.get("group") or ""] += 1
        entry = {"stamp": stamp, "at": time.time(), "catalog": catalog, "by_id": by_id,
                 "group_counts": group_counts}
        with self._lock:
            self._entries[provider_id] = entry
        return entry


# ---------------------------------------------------------------- application state

class App:
    """Everything the request handler needs. One per server."""

    def __init__(self, store, hub=None, log_buffer=None):
        self.store = store
        self.hub = hub
        self.log_buffer = log_buffer or LOG_BUFFER
        self.catalogs = CatalogCache(store.data_dir)
        self.started = time.time()
        # sign-in accounts (users.json, outside config)
        self.users = authmod.Users(store.data_dir, lambda: store.get()["access"]["home_device_admin"])
        self.invites = invitesmod.Invites(store.data_dir)
        store.listeners.append(self._lineup_grants)
        self.sessions = authmod.Sessions(store.data_dir)
        self.devices = authmod.Devices(store.data_dir)
        self.identity = clientapi.identity(store.data_dir)   # {"id", "key"}: only the id is ever sent
        self.fails = authmod.FailLimit()
        self.xc_fails = authmod.FailLimit()   # app password retries never lock the web sign-in
        self.pin_fails = authmod.FailLimit()  # profile PINs, see _check_pin; a sign-in never clears it
        self.links = authmod.Links()
        self.media_uses = clientapi.MediaUses()
        self.renditions = renditions.Names(self.identity["key"])
        self.link_starts = authmod.FailLimit()   # every link a TV starts counts, by address
        self.tunnel = None          # app.tunnel.Tunnel, set by main (runs cloudflared)
        self.home_https = None      # app.homehttps.HomeHTTPS, set by main (the TLS port and its certificate)
        self.refresh_lock = threading.Lock()
        self.refresh_results = {}   # provider id -> last result dict
        self.refreshing = set()
        self.refresh_pending = set()
        self.dvr = None             # app.channels_dvr.Syncer, set by main (created on demand otherwise)
        self.vod = None             # app.vod.Library, set by main
        self.vod_plays = None       # app.vodproxy.Plays, set by main
        self.drm = drmrelay.Relay()
        self.ads = adbreaks.Ads()
        self.playing = playing.Plays()
        self.recorders = recorder.Recorders(Store(store.get()["recorder"]["root"]), self.drm, store.get)
        self.recorders.ended = self._recording_ended
        if hub is not None:
            hub.outside = lambda: self.drm.held() + self.recorders.active()
        self.plex = None            # app.plexserver.server.PlexService, set by main
        self.jellyfin = None        # app.jellyfin.Jellyfin, set by main
        self.emby = None            # app.emby.Emby, set by main
        self.jellyfin_live = None   # app.livetv.LiveSyncer for Jellyfin live TV, set by main
        self.emby_live = None       # app.livetv.LiveSyncer for Emby live TV, set by main
        self.egress = None          # app.egress.Prober, set by main (measures the VPN / WARP paths)
        self.guide = None           # app.guide.dvrguide.Timer, set by main (the Guide page's indexes)
        self._browser = None        # see browser
        self._plex_account = None   # see plex_account
        self._browser_lock = threading.Lock()   # making the browser, the watches and the Plex sign-in, once each
        self._dvr_lock = threading.Lock()       # making the DVR syncer on demand (see _dvr), once
        self._live_lock = threading.Lock()      # making a live syncer on demand (see _live), once per dest
        try:    # the Plex matching job compares each channel by the programs of its own guide (app.guide.plexjob)
            lazy("app.guide.plexjob").own_programs = lambda start, stop: self.browser.own_programs(start, stop)
        except ApiError:
            pass
        self._watches = None        # see watches
        self.fcsync = None          # app.fcsync.FcSync, set by main (turns FastChannels channels on and off)
        self.dvrmon = None          # app.dvrmon.Monitor, set by main (Channels DVR activity and viewing history)
        self.signals = None         # app.tunersignal.Signals, set by main (antenna signal figures)
        self.dvr_art = collections.OrderedDict()   # image URL -> (expires, content type, bytes)
        self.dvr_art_lock = threading.Lock()
        # The On demand page: each provider's titles in memory, and its unsaved changes on disk (like suggestions).
        self.ondemand_titles = ondemand.Catalogs()
        self.ondemand_draft = ondemand.Draft(store.data_dir)
        self.ondemand_episodes = ondemand.Episodes()
        self.health = None          # app.feedhealth.FeedHealth, set by main
        self.number_indexes = {}
        self.number_index_failure = None   # (DVR and regions, retry time) after a failed build
        self.number_lock = threading.Lock()
        self.home_host_warning = 0.0
        self.home_role_lock = threading.Lock()  # serialize role edits with home device creation and cap updates
        self.automatch_job = None   # {id, state, done, total, phase, started, finished, result, error}
        self.automatch_lock = threading.Lock()
        self.testing = set()        # provider ids with a Test already running (Test is synchronous)
        self.testing_lock = threading.Lock()
        self.dvr_devices = None     # (url, read at, devices, error, gen, monotonic): the lineup view's last Channels DVR read
        self.dvr_devices_lock = threading.Lock()   # one such read at a time; concurrent misses share its answer
        self.dvr_devices_gen = 0    # bumped by drop_dvr_devices: an in-flight read must not re-cache a pre-push answer;
                                    # a cached entry only counts while its gen is still current (see h_lineup_view)
        self.lineup_match = None    # the last Match the TV lineup run: {lineup, state, done, total, created, off, ...}
        # Unsaved Auto-match suggestions (the Channels page's checks included) live on disk until you Save or
        # Discard them, so a reload, another device or a restart never loses them and nothing is applied for you.
        self.suggestions_path = os.path.join(store.data_dir, "suggestions.json")
        self.automatch_path = os.path.join(store.data_dir, "automatch.json")
        self.suggestions_lock = threading.Lock()
        self.suggestions = self._read_json(self.suggestions_path, "suggestions")
        rev = self.suggestions.get("rev", 0)
        if not isinstance(self.suggestions.get("pending"), dict) or not isinstance(rev, int) or isinstance(rev, bool):
            self.suggestions = {}
        job = self._read_json(self.automatch_path, "auto-match result")
        if job.get("state") == "done" and isinstance(job.get("id"), str) and all(k in job for k in JOB_KEYS):
            self.automatch_job = job   # the last finished Auto-match, so a restart before it is reviewed loses nothing

    def _lineup_grants(self, old, new):
        """Config listener: a lineup made or gone (a save, a restore) leaves every user's grants, since its id is used
        again and a new lineup must not be theirs."""
        for lineup_id in {lu["id"] for lu in old.get("lineups") or []} ^ {lu["id"] for lu in new.get("lineups") or []}:
            self.invites.drop_lineup(lineup_id)   # first: an accept in between must not copy it onto a new user
            self.users.drop_lineup(lineup_id)

    @property
    def plex_account(self):
        """The one Plex sign-in, Connect to Plex (app.guide.plexaccount.Account), made when first asked for."""
        with self._browser_lock:
            if self._plex_account is None:
                self._plex_account = lazy("app.guide.plexaccount").Account(
                    self.store.data_dir, on_done=lambda: wake_scheduler(guide=True), setup=self._plex_setup,
                    undo_setup=lambda: self.plex.connector.disconnect(force_lookup=True) if self.plex is not None else None)
            return self._plex_account

    def _plex_setup(self, token):
        """Set up the Plex server with a fresh sign-in (claim, name, control libraries): its message, or None where
        coax serves nothing to Plex (not available, switched off, no identity server URL). May raise ConnectError."""
        if not configmod.plex_available() or self.plex is None:
            return None
        connector = self.plex.connector
        if not (connector.get_settings() or {}).get("identity_url"):
            return None
        message = connector.finish(token)
        log.info("Plex: Connect finished: %s", message)
        if connector.on_done is not None:
            try:
                connector.on_done()
            except Exception:  # noqa: BLE001 - the connect itself worked
                log.exception("Plex: could not look again for the sidecar after Connect")
        return message

    @property
    def browser(self):
        """app.guide.browse.Browser, what the Guide page shows. Made on first use."""
        with self._browser_lock:
            if self._browser is None:
                self._browser = lazy("app.guide.browse").Browser(self.store.get, self.catalogs)
            return self._browser

    @property
    def watches(self):
        """app.watch.Watches, the Guide page's browser watches. Made on first use."""
        with self._browser_lock:
            if self._watches is None:
                self._watches = lazy("app.watch").Watches(lambda: self.hub, self.store.get)
            return self._watches

    @staticmethod
    def _read_json(path, what):
        try:
            with open(path, "rb") as handle:
                data = json.loads(handle.read() or b"{}")
            return data if isinstance(data, dict) else {}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            log.warning("could not read the saved %s (%s); starting without it", what, exc)
            return {}

    def save_automatch(self, job):
        try:
            configmod.atomic_write(self.automatch_path, json.dumps(job).encode())
        except Exception as exc:  # noqa: BLE001 - a result that cannot be kept on disk is still shown
            log.warning("could not save the auto-match result: %s", exc)

    def limit_of(self, place, asked):
        """(max height, max kbps) of a viewer (Handler._viewer), 0 for one that is not set, or None without a limit:
        Settings' for that place and the ones its address asked for, whichever is lower."""
        server = (self.store.get().get("quality") or {}).get(place) or {}
        out = tuple(min(filter(None, (server.get(key), own)), default=0) for key, own in zip(configmod.QUALITY_LIMITS, asked))
        return out if any(out) else None

    def relimit(self):
        """After Settings changed: a stream that plays gets its new limit now, not at the app's next look."""
        if self.hub is not None:
            self.hub.relimit(self.limit_of)

    def forget_suggestions(self):
        """After a backup restore: channel ids can be handed out again, so held suggestions no longer fit."""
        with self.suggestions_lock:
            self.suggestions = {"rev": self.suggestions.get("rev", 0) + 1, "job_id": None, "pending": {}}
            self.automatch_job = None
            for path in (self.suggestions_path, self.automatch_path):
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    log.warning("could not remove %s: %s", path, exc)

    def edit_held(self, change):
        """Change the held suggestions on the server (change(pending) edits it in place, returns True if it did).
        The version moves on, so an open Channels page takes the new copy instead of saving over it."""
        with self.suggestions_lock:
            pending = copy.deepcopy(self.suggestions.get("pending") or {})
            if not change(pending):
                return False
            data = dict(self.suggestions, rev=self.suggestions.get("rev", 0) + 1, pending=pending,
                        saved_at=now_iso())
            try:
                configmod.atomic_write(self.suggestions_path, json.dumps(data).encode())
            except OSError as exc:
                log.warning("could not save the held suggestions: %s", exc)
            self.suggestions = data
            return True

    # -- refresh
    def start_refresh(self, provider_id, wait=False):
        with self.refresh_lock:
            provider = find_provider(self.store.get(), provider_id)
            if provider_id in self.refreshing:
                return {"provider": provider_id, "state": "running"}
            self.refreshing.add(provider_id)
            previous = self.refresh_results.get(provider_id)
            self.refresh_results[provider_id] = dict(previous or {},
                                                     state="running", started_at=now_iso())
        if wait:
            return self._refresh(copy.deepcopy(provider), previous)
        threading.Thread(target=self._refresh, args=(copy.deepcopy(provider), previous), name="refresh-" + provider_id,
                         daemon=True).start()
        return {"provider": provider_id, "state": "running"}

    def _refresh(self, provider, previous=None):
        pid = provider["id"]
        started = time.time()
        result = {"provider": pid, "name": provider.get("name", ""), "started_at": now_iso(), "at": now_iso()}
        stale_error = ()
        try:
            catalog_module = lazy("app.providers.catalog")
            stale_error = catalog_module.StaleRefresh
            old_entry = self.catalogs.get(pid)
            old_ids = set(old_entry["by_id"]) if old_entry else None
            excluded = self._manual_tv_exclusions(pid, first=old_entry is None)
            options = {"get_config": self.store.get} if provider.get("type") == "fastchannels" else {}
            report = catalog_module.refresh(provider, **options) or catalog_module.load(pid) or {}
            self.catalogs.invalidate(pid)
            streams = report.get("streams") or []
            new_ids = {str(s.get("stream_id")) for s in streams}
            selected = set(provider.get("groups") or [])
            if "added_selected" not in report:
                # Older catalog modules return only the catalog; work out the change report here.
                previous_ids = old_ids if old_ids is not None else set()
                report = dict(report)
                report["added"] = [str(s.get("stream_id")) for s in streams
                                   if str(s.get("stream_id")) not in previous_ids]
                report["added_selected"] = [str(s.get("stream_id")) for s in streams
                                            if str(s.get("stream_id")) not in previous_ids
                                            and s.get("group") in selected]
                report["removed"] = sorted(previous_ids - new_ids)
            removed = list(report.get("removed") or [])
            result.update(ok=True, error="", state="ok", streams=len(streams),
                          groups=len(report.get("groups") or []),
                          added=len(report.get("added_selected") or []),
                          vanished=removed[:500], vanished_count=len(removed),
                          updated=report.get("updated", 0))
            if old_ids is not None:
                auto = self.on_refresh(provider, report)
                if auto:
                    result["auto_added"] = auto
            else:
                self._remember_tv_groups()
                if self.guide is not None:
                    self.guide.wake_events()
            # Scheduled downloads already refresh the guide. A manual one normally leaves it alone,
            # but moving a channel into or out of a restricted group changes ordinary XMLTV entries.
            if excluded != self._manual_tv_exclusions(pid, first=old_entry is None):
                wake_scheduler(guide=True)
        except stale_error:
            result.update(state="superseded", stale=True)
        except Exception as exc:  # noqa: BLE001 - a refresh failure keeps the old catalog
            message = exc.message if isinstance(exc, ApiError) else redact(str(exc), provider)
            result.update(ok=False, state="error", error=message)
            log.error("refresh of %s failed, keeping the last good catalog: %s", provider.get("name") or pid,
                      message)
        result["finished_at"] = now_iso()
        result["seconds"] = round(time.time() - started, 2)
        with self.refresh_lock:
            self.refreshing.discard(pid)
            if result.get("stale"):
                current = next((p for p in self.store.get()["providers"] if p["id"] == pid), None)
                if previous and current and current.get("type") == provider.get("type"):
                    self.refresh_results[pid] = previous
                else:
                    self.refresh_results.pop(pid, None)
            else:
                self.refresh_results[pid] = result
            retry = pid in self.refresh_pending
            self.refresh_pending.discard(pid)
        if retry:
            try:
                self.start_refresh(pid)
            except ApiError:
                pass  # provider deleted while the old read was finishing
        return result

    def provider_num(self, channel):
        """The provider's own channel number for a channel ("" when unknown), from the stream it was numbered by
        (config.number_stream), so reordering its streams never renumbers a lineup sorted by provider number."""
        ref = channel.get("number_stream") or (channel.get("streams") or [None])[0]
        if not ref:
            return ""
        try:
            entry = self.catalogs.get(ref["provider"])
        except ApiError:
            return ""
        stream = entry["by_id"].get(ref["stream_id"]) if entry else None
        return str((stream or {}).get("num") or "")

    def with_provider_numbers(self, cfg):
        cfg = copy.deepcopy(cfg)
        for ch in cfg["channels"]:
            ch["_pnum"] = self.provider_num(ch)
        return cfg

    def main_profile(self, user_id):
        """The id of the user's main profile, None without such a user."""
        user = self.users.get(user_id)
        return user and (next(p for p in user["profiles"] if p["owner"])["id"] or user["id"])

    def _recording_ended(self, rec):
        """Tells each profile that started a recording how it ended (Recorders.ended)."""
        if self.health is None:
            return
        channel, title = rec["channel"], (rec.get("program") or {}).get("title")
        what = "%s on %s" % (title, channel["name"]) if title else channel["name"]
        planned, saved = rec["end"] - rec["start"], rec.get("duration")
        kind, popup = "recording_stopped", True
        if rec.get("removed_by_limit"):
            text = "%s was deleted to stay within the recording limits in Settings." % what
        elif rec["state"] != "done":
            text = "%s stopped early: %s." % (what, rec["reason"])
        elif saved is not None and saved < 0.9 * planned:   # a source that died ends as done too
            minutes = math.ceil(round(planned, 3) / 60)   # up: "5 of 5" would read as whole; 600.0000002 is 10
            text = "Only %d of %d minutes of %s were saved." % (saved // 60, minutes, what)
        else:
            kind, popup, text = "recording_done", False, what + " is ready."
        told = set()
        for profile in rec.get("profiles") or [None]:
            try:
                profile = profile or self.main_profile(rec["owner"])
                if not profile:
                    log.warning("cannot tell how recording %s ended: its owner has no profile", rec["id"])
                elif profile not in told:
                    told.add(profile)
                    self.health.note(kind, channel["name"], text, to={"profile": profile}, popup=popup,
                                     uid=channel["uid"])
            except Exception as error:  # noqa: BLE001 - one failure must not cost the others their alert
                log.warning("cannot tell how recording %s ended: %s", rec["id"], type(error).__name__)

    def drop_dvr_devices(self):
        """The DVR sync pushed: the lineup view's cached /devices answer is pre-push now. Lock-free:
        never queue the sync thread behind a slow DVR read holding dvr_devices_lock. The generation
        bump is a read-modify-write, so two concurrent drops may bump it once between them; that is
        enough, because readers only compare equality with the generation they read at. The bump stops
        a read already in flight from re-caching the answer it started before the push, and invalidates
        a stale entry a racing reader stored between its check and its assignment (its stored gen is
        no longer current)."""
        self.dvr_devices_gen += 1
        self.dvr_devices = None

    def lineup_m3u(self, cfg, lineup_id, part=None, livetv=False):
        """A lineup's M3U as Channels DVR gets it (provider numbers applied when the lineup sorts by them).
        The DVR sync compares this text, so a provider renumbering is pushed like any other change.
        part "ts"/"hls": that part of a split lineup (numbers over the whole lineup either way).
        livetv=True passes through to output.m3u, skipping direct HLS and direct_url so every URL
        is {base}/stream/<uuid>.ts (for the /livetv/<lineup>.m3u route)."""
        if find_lineup(cfg, lineup_id).get("sort") == "provider":
            cfg = self.with_provider_numbers(cfg)
        return lazy("app.guide.output").m3u(cfg, lineup_id, part, livetv=livetv)

    def _manual_tv_exclusions(self, pid, first):
        """Restricted channel ids per lineup for this provider. Only read local caches."""
        try:
            cfg = self.store.get()
            if not any(p["id"] == pid and p.get("tv_only_groups") for p in cfg["providers"]):
                return set()
            from app.guide import events, livetv, output
            channels = {ch["id"]: ch for ch in cfg["channels"] if ch.get("enabled", True)
                        and (events.main_ref(cfg, ch) or {}).get("provider") == pid}
            excluded = set()
            for lineup in cfg["lineups"]:
                if not lineup.get("enabled", True):
                    continue
                # The first download skips on_refresh, so no syncer has been asked to rebuild.
                if not first and (self.dvr is not None and _dvr_rebuilds_xmltv(cfg, lineup)
                                  or self.jellyfin_live is not None and livetv.lineup_dest_on(cfg, lineup, "jellyfin")
                                  or self.emby_live is not None and livetv.lineup_dest_on(cfg, lineup, "emby")):
                    continue
                members = (channels[cid] for cid in lineup["channels"] if cid in channels)
                excluded.update((lineup["id"], cid) for cid in output.tv_only_exclusions(cfg, lineup, members))
            return excluded
        except Exception:  # noqa: BLE001 - never break a provider refresh
            log.exception("could not check TV exclusions for provider %s", pid)
            return set()

    def _remember_tv_groups(self):
        # The provider copy that started a download can predate a group edit.
        try:
            lazy("app.guide.output").remember_tv_groups(self.store)
        except Exception:  # noqa: BLE001 - never break a refresh
            log.exception("could not remember TV groups after catalog refresh")

    def on_refresh(self, provider, report):
        """Hook after every successful refresh (manual or scheduled): auto_add new streams. Returns count."""
        self.catalogs.invalidate(provider.get("id"))
        if self.dvr is not None:
            # New provider numbers change the M3U of lineups sorted by them; the syncer pushes only real changes.
            try:
                self.dvr.on_change(None, None)
            except Exception:  # noqa: BLE001 - never break a refresh
                log.exception("could not start a Channels DVR sync after the refresh of %s", provider.get("id"))
        if self.fcsync is not None and provider.get("type") == "fastchannels":
            self.fcsync.wake()            # FC may have turned channels off or moved play addresses
        if self.plex is not None:
            self.plex.refresh_library()   # new on-demand titles show in Plex (rebuilt in the Plex thread)
        for server in (self.jellyfin, self.emby):
            if server is not None:
                server.request()          # new on-demand titles get their files (written in that server's thread)
        for live in (self.jellyfin_live, self.emby_live):
            if live is not None:
                try:
                    live.request()        # provider names/numbers may have changed: push live tuner/guide updates
                except Exception:  # noqa: BLE001 - never break a refresh
                    log.exception("could not start a live TV sync after the refresh of %s", provider.get("id"))
        try:
            lazy("app.guide.events").record_names(self.store.get(), provider.get("id"))
        except Exception:  # noqa: BLE001 - never break a refresh
            log.exception("could not record slot names for provider %s", provider.get("id"))
        if self.guide is not None:
            self.guide.wake_events()      # reads the names just recorded
        try:
            self._apply_renamed(provider.get("id"), report.get("renamed") or {})
        except Exception:  # noqa: BLE001 - never break a refresh
            log.exception("could not carry renamed stream ids over for provider %s", provider.get("id"))
        try:
            if self.health is not None and report.get("new_bridged"):
                self.health.lift_drm(provider.get("id"), report["new_bridged"])
        except Exception:  # noqa: BLE001 - never break a refresh
            log.exception("could not end the DRM blocks of streams now at a bridge of provider %s", provider.get("id"))
        self._remember_tv_groups()
        try:
            cfg = self.store.get()
            current = next((p for p in cfg["providers"] if p["id"] == provider.get("id")), None)
            if not current or not current.get("auto_add"):
                return 0
            ids = [str(i) for i in report.get("added_selected") or []]
            streams = report.get("streams") or []
            if not ids or (streams and len(report.get("added") or []) >= len(streams)):
                return 0   # nothing new, or a first download (everything counts as new)
            by_id = {str(s.get("stream_id")): s for s in report.get("streams") or []}
            entry = None if by_id else self.catalogs.get(current["id"])
            if entry:
                by_id = entry["by_id"]
            return self._auto_add(current["id"], [by_id[i] for i in ids if i in by_id])
        except Exception:  # noqa: BLE001 - never break a refresh
            log.exception("auto add failed for provider %s", provider.get("id"))
            return 0

    def _apply_renamed(self, provider_id, renamed):
        """The provider gave a stream a new id but kept its URL: point channels at the new id, so the channel
        keeps playing the same stream (and keeps its order and Disable state)."""
        renamed = {str(k): str(v) for k, v in renamed.items()}
        if not renamed:
            return 0

        def follow_held(pending):   # a held suggestion of a renamed stream would be saved as a vanished one
            changed = False
            for item in pending.values():
                for b in item.get("backups") or []:
                    if b.get("provider") == provider_id and str(b.get("stream_id")) in renamed:
                        b["stream_id"], changed = renamed[str(b["stream_id"])], True
            return changed
        self.edit_held(follow_held)
        if self.health is not None:
            self.health.rename(provider_id, renamed)   # blocks and strikes follow the stream
        if not any(r["provider"] == provider_id and str(r["stream_id"]) in renamed
                   for c in self.store.get()["channels"] for r in c["streams"]):
            return 0   # no channel uses a renamed stream: leave the config file alone

        def mutate(cfg):
            moved = 0
            for channel in cfg["channels"]:
                have = {r["stream_id"] for r in channel["streams"] if r["provider"] == provider_id}
                anchor = channel.get("number_stream") or {}
                for ref in channel["streams"]:
                    new = renamed.get(str(ref["stream_id"])) if ref["provider"] == provider_id else None
                    if new and new not in have:
                        if (anchor.get("provider"), anchor.get("stream_id")) == (provider_id, str(ref["stream_id"])):
                            anchor["stream_id"] = new
                        have.discard(ref["stream_id"])
                        ref["stream_id"] = new
                        have.add(new)
                        moved += 1
            return moved
        moved = self.store.update(mutate)
        if moved:
            log.info("provider %s renamed %d streams; channels follow them", provider_id, moved)
        return moved

    def _auto_add(self, provider_id, streams):
        """Add new streams as disabled channels unless a channel already uses them."""
        if not streams:
            return 0

        def mutate(cfg):
            used = {(r["provider"], r["stream_id"]) for c in cfg["channels"] for r in c["streams"]}
            created = []
            for stream in streams:
                ref = (provider_id, str(stream.get("stream_id")))
                if ref in used:
                    continue
                event = in_event_group(find_provider(cfg, provider_id), stream)
                channel = configmod.new_channel(cfg, channel_fields_from_stream(provider_id, stream, event=event))
                channel["enabled"] = False
                channel["number"] = next_free_number(cfg)
                cfg["channels"].append(channel)
                lineup = default_lineup(cfg)
                if lineup:
                    lineup["channels"].append(channel["id"])
                created.append(channel["id"])
                used.add(ref)
            return created
        created = self.store.update(mutate)
        if created:
            log.info("auto-added %d disabled channels from %s", len(created), provider_id)
        return len(created)

    def refresh_status(self):
        results = {}
        try:
            scheduler = importlib.import_module("app.providers.scheduler")
            getter = getattr(scheduler, "last_results", None) or getattr(scheduler, "status", None)
            if callable(getter):
                for item in _as_list(getter()):
                    if isinstance(item, dict) and item.get("provider"):
                        results[item["provider"]] = item
        except Exception:  # noqa: BLE001 - scheduler is optional for the status page
            pass
        with self.refresh_lock:
            for pid, item in self.refresh_results.items():
                existing = results.get(pid)
                if not existing or (item.get("at") or item.get("started_at") or "") >= (
                        existing.get("at") or existing.get("started_at") or ""):
                    results[pid] = dict(item)
        return results


def _as_list(value):
    if isinstance(value, dict):
        out = []
        for key, item in value.items():
            if isinstance(item, dict):
                item = dict(item)
                item.setdefault("provider", key)
                out.append(item)
        return out
    return list(value or [])


# ---------------------------------------------------------------- config lookups

def address_only(url):
    """Scheme and host of an address: its user info, path and query can hold a login."""
    scheme, host = re.match(r"([a-z][a-z0-9+.-]*://)?([^/?#]*)", str(url or "").strip(), re.I).groups()
    return (scheme or "") + host.rpartition("@")[2]


LINE_LOGIN = ("username", "password", "search", "replace")   # an M3U line's rewrite can hold a login too
PROVIDER_ADDRESSES = ("server", "m3u_url", "xmltv_url")
# What signs coax in to another server, address included (a stored key goes to that address): Connect is an admin's. So
# are the addresses coax asks itself and answers from: at its own port it gets in from 127.0.0.1 without a sign-in, and
# apps send their token to the Base URL.
ADMIN_SETTINGS = {"channels_dvr": ("url",), "server": ("base_url", "port"),
                  "jellyfin": ("url", "api_key", "token", "user"), "emby": ("url", "api_key"),
                  "mail": tuple(configmod.default_mail()),
                  "plex": ("identity_url", "identity_dir")}


def hide_logins(provider):
    """A provider (in place) as an account below admin sees it: no login, and of each address only the host."""
    for line in provider.get("lines") or []:
        for key in LINE_LOGIN:
            line.pop(key, None)
        line["server"] = address_only(line.get("server"))
    for key in PROVIDER_ADDRESSES:
        provider[key] = address_only(provider.get(key))
    for row in provider.get("bridges") or []:
        row["url"] = address_only(row.get("url"))
    provider["logins_hidden"] = True
    return provider


def main_provider(cfg, ch):
    """The provider of the channel's main stream (output.main_ref), or None."""
    from app.guide import output
    return output.main_ref(cfg, ch)[1]


HIDDEN_GROUP = re.compile(r" \(hidden [0-9a-f]{12}\)$")


def group_label(logins, key, name):
    """A provider group's name as an account below admin sees it, and picks it by. Without its login two names can be the
    same, or empty: a mark tells them apart. It is keyed: a plain hash would let a guess at the login be checked."""
    shown = logins.text(name)
    if shown == name:
        return name
    mark = hmac.new(key.encode(), name.encode("utf-8", "surrogatepass"), "sha256").hexdigest()[:12]
    return "%s (hidden %s)" % (shown or "Group", mark)


def rename_groups(row, name):
    """A provider or a lineup, or a save or an answer about its groups (in place), with name() of each group name in it."""
    for key in ("groups", "tv_only_groups", "movies", "series", "collections", "collections_off"):
        if isinstance(row.get(key), list):
            row[key] = [name(g) if isinstance(g, str) else g for g in row[key]]
    for key in ("event_groups", "tv_only_changes", "source_errors"):
        if isinstance(row.get(key), dict):
            row[key] = {name(g): value for g, value in row[key].items()}
    for key in ("vod", "library", "all", "plex_all", "jellyfin_all", "emby_all"):   # not the picks: title ids
        if isinstance(row.get(key), dict):
            rename_groups(row[key], name)
    return row


def keep_logins(body, stored):
    """Put the stored logins and addresses back in body, a provider saved (or tested) by an account below admin.
    Another address is refused, not just another login: coax would send the stored login there."""
    def keep(new, old, keys):
        for key in keys:
            if key in new and new[key] not in (old.get(key), address_only(old.get(key))):
                raise ApiError(403, "only an admin can change a provider's type or address")
            new[key] = old.get(key)
    keep(body, stored, PROVIDER_ADDRESSES)
    if body.setdefault("type", stored["type"]) != stored["type"]:
        raise ApiError(403, "only an admin can change a provider's type or address")
    if any(key in body for key in ("bridges", "bridge", "bridge_tunes")):
        rows = lazy("app.providers.fastchannels").bridge_rows(stored) if stored["type"] == "fastchannels" else []
        if "bridge" in body or "bridge_tunes" in body or body.pop("bridges") not in (
                rows, [dict(row, url=address_only(row["url"])) for row in rows]):
            raise ApiError(403, "only an admin can change a provider's DRM bridges")
    lines = body.setdefault("lines", copy.deepcopy(stored["lines"]))
    if not isinstance(lines, list) or not all(isinstance(line, dict) for line in lines) \
            or sorted(str(line.get("id")) for line in lines) != sorted(line["id"] for line in stored["lines"]):
        raise ApiError(403, "only an admin can add or remove a provider's lines")
    old_lines = {line["id"]: line for line in stored["lines"]}
    for line in lines:
        old = old_lines[str(line["id"])]
        keep(line, old, ("server",))
        line.update({key: old.get(key, "") for key in LINE_LOGIN})


def shown_source(source):
    """An XMLTV source for an account below admin: of its address only the host, since a key can be in any part of it."""
    return dict(source, url=address_only(source.get("url")))


def hide_text_logins(logins, row, label):
    """A stream or channel (in place) as an account below admin sees it. One without a name in its M3U is named by its
    URL, login included: label stands for that."""
    if row.get("name"):
        row["name"] = logins.text(row["name"]) or label
    if "group" in row:
        row["group"] = logins.text(row["group"])
    if "logo" in row:
        row["logo"] = logins.link(row["logo"])
    return row


def keep_text_logins(logins, body, stored):
    """The other way around, for a save of a channel: what was sent back as it was shown stands for the stored one."""
    shown = hide_text_logins(logins, dict(stored), "Channel %s" % stored["id"])
    for key in ("name", "group", "logo"):
        if key in body and key in shown and body[key] == shown[key]:
            body[key] = stored[key]


def title_label(logins, title):
    """The name of an on demand title as an account below admin sees it: one without a name in its M3U is named by its URL."""
    return logins.text(title.name) or "Title %s" % title.id


# The fields of an answer that are the name of a stream or channel, or a text that can have one in it.
NAMES = ("name", "channel", "channel_name", "title", "show", "episode_title", "group", "text", "why",
         "top_channel", "owner")


def hide_names(logins, value):
    """A copy of an answer about streams and channels (never of one that is saved back: hide_text_logins) as an account
    below admin sees it: a name with a login in it is what coax calls the stream or channel instead."""
    if isinstance(value, list):
        return [hide_names(logins, v) for v in value]
    if not isinstance(value, dict):
        return value
    out = {k: hide_names(logins, v) for k, v in value.items()}
    for key in NAMES:
        if out.get(key) and isinstance(out[key], str):
            out[key] = logins.text(out[key])
            if not out[key] and key == "name" and value.get("stream_id"):
                out[key] = "Stream %s" % value["stream_id"]
            elif not out[key] and key in ("name", "channel", "channel_name"):
                out[key] = ("Channel %s" % next((value[k] for k in ("channel_id", "channel", "id", "uid", "number")
                                                 if k != key and value.get(k)), "")).strip()
    if isinstance(out.get("groups"), list):
        out["groups"] = [logins.text(g) if isinstance(g, str) else g for g in out["groups"]]
    if isinstance(out.get("logo"), str):
        out["logo"] = logins.link(out["logo"])
    return out


def hide_texts(logins, value):
    """A copy of another server's answer as an account below admin sees it: any text in it can have a login."""
    if isinstance(value, list):
        return [hide_texts(logins, v) for v in value]
    if isinstance(value, dict):
        return {k: hide_texts(logins, v) for k, v in value.items()}
    return logins.text(value) if isinstance(value, str) else value


def keep_source_url(body, stored):
    """The other way around, for a save: the shown address stands for the stored one."""
    if body.get("url") == shown_source(stored)["url"]:
        body["url"] = stored.get("url") or ""


def find_provider(cfg, provider_id):
    for provider in cfg["providers"]:
        if provider["id"] == provider_id:
            return provider
    raise not_found("unknown provider %s" % provider_id)


def find_channel(cfg, channel_id):
    for channel in cfg["channels"]:
        if channel["id"] == channel_id:
            return channel
    raise not_found("unknown channel %s" % channel_id)


def find_playable(cfg, channel_id):
    """find_channel, else the live game channel with this id (app/sports/channels.py; never in config): what an
    engine asks about. A sports lookup that fails (its module not importable, its store unreadable) must never
    mask the unknown-channel answer: the original ApiError stands."""
    try:
        return find_channel(cfg, channel_id)
    except ApiError as exc:
        try:
            from app.sports import channels as games
            channel = games.find(cfg, id=channel_id)
        except Exception:  # noqa: BLE001 - no game channel is better than a 500 for an unknown channel
            log.exception("sports lookup failed for channel %s; answering unknown channel", channel_id)
            channel = None
        if channel is None:
            raise exc
        return channel


def default_lineup(cfg):
    """Where new channels go: the first lineup that is switched on. When every lineup is switched off, a new one
    is made for them (they have to go somewhere); with no lineups at all, none."""
    lineups = cfg["lineups"]
    lineup = next((l for l in lineups if l.get("enabled", True) is not False), None)
    if lineup is None and lineups:
        ids = {l["id"] for l in lineups}
        n = 2
        while "main-%d" % n in ids:
            n += 1
        lineup = {"id": "main-%d" % n, "name": "Main %d" % n, "guide": "per-channel", "sort": "manual",
                  "start_number": None, "channels": [], "enabled": True}
        lineups.append(lineup)
    return lineup


def find_lineup(cfg, lineup_id):
    for lineup in cfg["lineups"]:
        if lineup["id"] == lineup_id:
            return lineup
    raise not_found("unknown lineup %s" % lineup_id)


def fix_url(value):
    """Trim, repair 'http:/host' to 'http://host', drop trailing slashes."""
    text = str(value or "").strip()
    text = re.sub(r"^(https?):/*", lambda m: m.group(1).lower() + "://", text, flags=re.I)
    return text.rstrip("/")


def _playlist_key(url):
    from app.providers.fastchannels import http_origin
    parts = urllib.parse.urlsplit(url)
    # Preserve path, credentials and query case. Host names and default ports are equivalent.
    return (http_origin(parts), parts.username, parts.password, parts.path or "/", parts.query)


def normalize_bridges(provider, existing, rows):
    """Remember a tuner's ID by URL. Never recycle a retired slot while a viewer may still hold it."""
    from app.providers import fastchannels
    previous = {}
    for line in existing:
        try:
            previous[_playlist_key(fastchannels.playlist_url(line))] = line
        except ValueError:
            continue  # A malformed legacy address must still be removable in the editor.
    last = max([provider.get("last_bridge_id", 0)] +
               [1 if line["id"] == "bridge" else int(line["id"].split("-")[1]) for line in existing])
    seen = set()
    bridges = []
    for index, row in enumerate(rows, 1):
        address = row.get("url")
        # A playlist is a resource, not a base URL. Preserve its exact path and signed query.
        url = address.strip() if isinstance(address, str) else ""
        url = re.sub(r"^(https?):/*", lambda m: m.group(1).lower() + "://", url, flags=re.I)
        try:
            parts = urllib.parse.urlsplit(url)
            if (parts.scheme not in ("http", "https") or not parts.hostname or parts.port == 0
                    or parts.fragment or re.search(r"\s", url)):
                raise ValueError
        except ValueError:
            raise bad_request("each bridge needs a valid HTTP or HTTPS playlist URL")
        key = _playlist_key(url)
        if key in seen:
            raise bad_request("each bridge needs a different playlist URL")
        seen.add(key)
        tunes = row.get("max_streams", 1)
        if type(tunes) is not int or not 1 <= tunes <= 100:
            raise bad_request("the DRM bridge tune count must be a whole number from 1 to 100")
        fmt = row.get("format", "auto")
        if fmt not in ("auto", "ts", "hls"):
            raise bad_request("bridge format must be auto, ts or hls")
        line = configmod.default_line()
        legacy = False
        if key in previous:
            lid = previous[key]["id"]
            legacy = not previous[key].get("playlist")
            url = previous[key]["server"]
            if "enabled" in previous[key]:
                line["enabled"] = previous[key]["enabled"]
        else:
            last += 1
            lid = "bridge" if last == 1 else f"bridge-{last}"
        bridges.append(dict(line, id=lid, name=f"DRM bridge {index}",
                            server=url, playlist=not legacy, max_streams=tunes, bridge_format=fmt))
    provider["last_bridge_id"] = last
    return bridges


def check_base_url(url):
    """Refuse a Base URL coax cannot reach itself at (catches typos and wrong ports)."""
    if os.environ.get("COAX_SKIP_URL_CHECK") == "1":  # unit tests use fake hosts
        return
    if not re.match(r"^https?://[^\s/]+", url):
        raise bad_request("Base URL must look like http://192.168.1.50:7780")
    try:
        with urllib.request.urlopen(url + "/healthz", timeout=4) as r:
            if r.status == 200 and r.read(16).strip() == b"ok":
                return
    except Exception as exc:  # noqa: BLE001
        raise bad_request("coax can't reach itself at %s (%s). Check the address and port." %
                          (url, getattr(exc, "reason", None) or type(exc).__name__))
    raise bad_request("%s answered, but it is not this coax" % url)


_stream_in_event_group = None


def in_event_group(provider, stream):
    """The event-group rule lives in guide.events (stream_in_event_group); kept name for the callers here.
    Loaded lazily on first use and then kept, so the import happens once (not per call) without
    importing the guide stack at server start: a broken events module still fails only these routes."""
    global _stream_in_event_group
    if _stream_in_event_group is None:
        _stream_in_event_group = lazy("app.guide.events").stream_in_event_group
    return _stream_in_event_group(provider, stream)


def channel_fields_from_stream(provider_id, stream, event=False):
    from app.names import clean_name
    tvg_id = stream.get("tvg_id") or ""
    if "fc_tvg" in stream:
        # A bridged FC stream's own guide id is fc_tvg (the feed's, or empty while the feed
        # is down): seeding the hint from tvg_id could carry a preview-resolved id the
        # feed never names, which guide_fills could not replace with the real guide.
        tvg_id = stream.get("fc_tvg") or ""
    if event:   # XMLTV mode, but the guide is coax's event entries, never the provider's XMLTV (build_plan skips it)
        return {
            "name": clean_name(stream.get("name")) or "Stream %s" % stream.get("stream_id"),
            "group": clean_name(stream.get("group")),
            "logo": stream.get("logo") or "",
            "streams": [{"provider": provider_id, "stream_id": str(stream.get("stream_id"))}],
            "guide": {"mode": "xmltv", "station_id": "", "xmltv_id": tvg_id,
                      "xmltv_provider": provider_id if tvg_id else ""},
        }
    station = str(stream.get("station_id") or "").strip()
    # A FastChannels stream carries its Gracenote station: that is the one guide source (never also XMLTV).
    guide = ({"mode": "gracenote", "station_id": station, "xmltv_id": "", "xmltv_provider": ""} if station else
             # Gracenote by default; the provider's tvg-id is a hint for Auto-match until a station is picked.
             {"mode": "gracenote", "station_id": "", "xmltv_id": tvg_id,
              "xmltv_provider": provider_id if tvg_id else ""})
    return {
        "name": clean_name(stream.get("name")) or "Stream %s" % stream.get("stream_id"),
        "group": clean_name(stream.get("group")),
        "logo": stream.get("logo") or "",
        "streams": [{"provider": provider_id, "stream_id": str(stream.get("stream_id"))}],
        "guide": guide,
    }


def sports_game(g, follows=(frozenset(), frozenset()), picked=None, first=None):
    """A sports index game for the browser: only the listed fields, its league and teams marked "in_guide" from
    follows (league keys, team keys), each stream source cut to who carries it and why, a motorsport game's
    "session" and its league's "sessions" (from picked, app.sports.guide.sessions; None when not in the guide),
    and "watch": the Guide page row and feed of first (what its game channel starts on), else of its best non-UHD
    source, None without one. The
    stream id is the one the Guide page's rows and the watch page's address already carry; URLs and credentials never
    leave the server."""
    match = lazy("app.sports.match")
    # A cached index can still contain UHD feeds until the next successful match.
    sources = [s for s in g["sources"] if not match.is_uhd(s)]
    if first:    # the badge and the list lead with what Watch plays
        sources.sort(key=lambda s: (str(s.get("provider")), str(s.get("stream_id"))) != (str(first["provider"]), str(first["stream_id"])))
    # the networks carrying it, by the matcher's US-for-display rule, de-duplicated there
    on = [c["name"] for c in match.us_broadcasts(g.get("broadcasts"))]
    best = first or (sources[0] if sources else None)
    watch = None
    if best and best.get("provider") and best.get("stream_id") not in (None, ""):
        pid, sid = str(best["provider"]), str(best["stream_id"])
        watch = {"row": "s:%s/%s" % (pid, sid), "provider": pid, "stream_id": sid}
    more, league = {}, {}
    if g.get("sport") == "Motorsport":
        more = {"session": lazy("app.sports.guide").session(g)}
        league = {"sessions": (picked or {}).get(g["league"].get("key"))}
    elif g.get("sport") == "Combat":
        estimate = lazy("app.sports.guide").estimated_card_end(g)
        if estimate is not None:
            more["estimated_end"] = estimate
    if (g.get("details") or {}).get("desc"):
        more["desc"] = g["details"]["desc"]
    if (g.get("details") or {}).get("image"):
        more["image"] = g["details"]["image"]
    return {"key": g["key"], "start": g["start"], "stop": g["stop"], "title": g["title"], **more,
            "timed": g.get("timed", True), "final": bool(g.get("final")),
            "league": {**g["league"], "in_guide": g["league"].get("key") in follows[0], **league},
            "teams": [{**t, "in_guide": t.get("key") in follows[1]} for t in g["teams"]], "badge": match.badge(sources), "on": on,
            "sources": [{"provider": s.get("provider_name") or s.get("provider") or "",
                         "provider_id": str(s.get("provider") or ""), "provider_kind": s.get("provider_kind") or "",
                         "name": s.get("name") or "",
                         # FastChannels only: its group is the service. An M3U group title can carry a login.
                         "group": (s.get("group") or "") if s.get("provider_kind") == "fastchannels" else "",
                         "why": s.get("why") or (s.get("evidence") if isinstance(s.get("evidence"), str) else "")}
                        for s in sources],
            "watch": watch}


def parse_int(value, what, default=None, low=None, high=None):
    if value in (None, ""):
        if default is None:
            raise bad_request("%s is required" % what)
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise bad_request("%s must be a whole number" % what)
    if isinstance(value, bool):
        raise bad_request("%s must be a whole number" % what)
    if low is not None and number < low:
        raise bad_request("%s must be at least %s" % (what, low))
    if high is not None and number > high:
        raise bad_request("%s must be at most %s" % (what, high))
    return number


def stream_refs(value, what="streams"):
    if not isinstance(value, list):
        raise bad_request("%s must be a list of {provider, stream_id}" % what)
    refs = []
    for item in value:
        if not isinstance(item, dict) or not item.get("provider") or item.get("stream_id") in (None, ""):
            raise bad_request("each entry of %s needs provider and stream_id" % what)
        ref = {"provider": str(item["provider"]), "stream_id": str(item["stream_id"])}
        if item.get("disabled") is True:
            ref["disabled"] = True   # never played and never used as a backup; stays listed
        refs.append(ref)
    return refs


def stream_sig(refs):
    """A stream list as comparable signatures: (provider, stream_id, disabled) per ref, in order."""
    return [(r["provider"], r["stream_id"], bool(r.get("disabled"))) for r in refs]


def number_value(text):
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def format_number(value):
    return str(int(value)) if float(value).is_integer() else ("%.1f" % value)


def lineup_source_clashes(cfg, lineup):
    """All (source key, other lineup id) collisions for a lineup (channels_dvr.source_clashes):
    edits compare the full set before/after, so a second collision cannot hide behind a first."""
    return lazy("app.channels_dvr").source_clashes(cfg, lineup)


def _sends_own_numbers(lineup, cfg):
    """Whether a lineup sends channels' own stored numbers (not position numbers): DVR
    "ignore" numbering assigns the numbers itself, so none are sent (checked first, as the
    lineup view does); then a TV lineup (its stations unread — the DVR down or no cached
    table — fall back to each channel's own number, so it sends stored numbers then); then
    a start number. The TV read is the cached table only (empty DVR url): these checks run
    under the config lock, where lineup_numbers' in-place fetch (up to 5 s) must never happen."""
    if (lineup.get("dvr") or {}).get("numbering") == "ignore":
        return False
    if lineup.get("number_lineup"):
        try:
            from app.guide import gracenote
            return not gracenote.lineup_numbers("", lineup["number_lineup"]).get("stations")
        except Exception:  # noqa: BLE001 - _real_numbers falls back to own numbers on a failed read too
            log.warning("could not read the TV numbers of lineup %s for a channel save", lineup["id"])
            return True
    if isinstance(lineup.get("start_number"), int) and not isinstance(lineup.get("start_number"), bool):
        return False
    return True


def _dvr_rebuilds_xmltv(cfg, lineup):
    """DVR sync rebuilds XMLTV on membership changes, except for station-only sources."""
    dvr = cfg.get("channels_dvr") or {}
    return bool(dvr.get("url") and dvr.get("enabled", True) and lineup.get("dvr") and lineup.get("guide") != "gracenote")


def _check_tv_only_edits(cfg, provider, previous):
    """Lifting a TV-only restriction can send a whole group at once, even splitting
    an all-HLS lineup. Compare each affected lineup once, leaving old clashes editable.
    Return whether a lineup needs an XMLTV rebuild outside the Channels DVR sync."""
    from app.guide import output
    if set(previous.get("tv_only_groups") or []) == set(provider.get("tv_only_groups") or []):
        return False
    before = dict(cfg, providers=[previous if p is provider else p for p in cfg["providers"]])
    changed = {ch["id"] for ch in cfg["channels"]
               if output.in_tv_only_group(before, ch) != output.in_tv_only_group(cfg, ch)}
    refresh = False
    for lineup in cfg["lineups"]:
        if changed.isdisjoint(lineup["channels"]) or not lineup.get("enabled", True):
            continue
        lid = lineup["id"]
        was = {ch["id"] for ch in output.listed_channels(before, lid)}
        listed = output.listed_channels(cfg, lid)
        now = {ch["id"] for ch in listed}
        if changed.isdisjoint(was ^ now):
            continue
        if not _dvr_rebuilds_xmltv(cfg, lineup):
            refresh = True
        joining = now - was
        if changed.isdisjoint(joining):
            continue
        if lineup.get("direct_hls"):
            clashes = lineup_source_clashes(cfg, lineup) - lineup_source_clashes(before, lineup)
            if clashes:
                key, other = min(clashes)
                raise bad_request("this change would make lineup %s share Channels DVR source %s "
                                  "with lineup %s" % (lid, key, other))
        if not _sends_own_numbers(lineup, cfg):
            continue
        # A new split can start sending games beside an unchanged member.
        held = {number_value(n) for _, n, _ in output.games(cfg, lineup)}
        old_held = {number_value(n) for _, n, _ in output.games(before, lineup)} if held else set()
        seen = {}
        for ch in listed:
            value = number_value(ch.get("number"))
            if value is None:
                continue
            if value in seen and (ch["id"] in joining or seen[value] in joining):
                raise bad_request("number %s is already used by another channel in lineup %s"
                                  % (ch["number"], lid))
            seen[value] = ch["id"]
            if value in held and (ch["id"] in joining or value not in old_held):
                raise bad_request("number %s is held by a live game channel in lineup %s"
                                  % (ch["number"], lid))
    return refresh


def _sent_baseline(cfg, channel_id, lineup_ids, want_sent=True):
    """(orig_clashes, orig_sent, before_games) for a channel in the given lineups, read before
    a save changes it: clash sets per lineup, (only when want_sent) the own-number lineups
    already sending the channel, and whether each lineup sent games before the save — the
    listing reads are skipped for saves that cannot change sent-ness."""
    orig_clashes, orig_sent, before_games = {}, set(), {}
    for lineup in cfg["lineups"]:
        if lineup["id"] not in lineup_ids:
            continue
        orig_clashes[lineup["id"]] = lineup_source_clashes(cfg, lineup)
        try:
            from app.guide import output as _o
            before_games[lineup["id"]] = bool(_o.games(cfg, lineup))
        except Exception:  # noqa: BLE001 - treated as already eligible: no transition check
            log.warning("could not list game channels of lineup %s for a channel save", lineup["id"])
            before_games[lineup["id"]] = True
        if not want_sent or not _sends_own_numbers(lineup, cfg):
            continue
        try:
            from app.guide import output as _o
            if channel_id in {ch["id"] for ch in _o.listed_channels(cfg, lineup["id"])}:
                orig_sent.add(lineup["id"])
        except Exception:  # noqa: BLE001 - treated as sent, like the guard's own failed lookup
            log.warning("could not tell whether lineup %s sends channel %s for a channel save",
                        lineup["id"], channel_id)
            orig_sent.add(lineup["id"])
    return orig_clashes, orig_sent, before_games


def _resulting_state_refusal(cfg, channel, orig_clashes, game_trigger, check_clash=True, before_games=None):
    """Why a save's resulting channel state must be refused, else None: ("clash", (key, other),
    lineup) for a newly created DVR source collision in any lineup the channel now belongs to
    (skipped when check_clash is False — bulk enable already compared clash sets batch-wide),
    or ("game", (value, lineup), lineup) when a number is held by a live game in a lineup
    game_trigger(lineup_id) selects — the edited channel's own number, or, when the save makes
    a lineup start sending games (before_games says it sent none), any listed channel's stored
    number in that lineup. Callers format their own refusal (400 vs stale)."""
    for lineup in cfg["lineups"] if check_clash else ():
        if channel["id"] not in lineup["channels"]:
            continue
        new = lineup_source_clashes(cfg, lineup) - orig_clashes.get(lineup["id"], set())
        if new:
            return ("clash", sorted(new)[0], lineup)
    if before_games:
        # Game eligibility transition (e.g. an all-HLS lineup gains a split): every listed
        # channel's stored number is checked now, including channels this save did not edit.
        from app.guide import output as _output
        for lineup in cfg["lineups"]:
            if channel["id"] not in lineup["channels"] or before_games.get(lineup["id"], True):
                continue
            if not _sends_own_numbers(lineup, cfg):
                continue
            try:
                held = {number_value(str(n)) for _ch, n, _nm in _output.games(cfg, lineup)}
                if not held:
                    continue
                listed = _output.listed_channels(cfg, lineup["id"])
            except Exception:  # noqa: BLE001 - a failed lookup must not fail a save (fails open)
                log.warning("could not list game channels of lineup %s for a channel save", lineup["id"])
                continue
            for ch in listed:
                v = number_value(str(ch.get("number") or ""))
                if v is not None and v in held:
                    return ("game", (v, lineup), lineup)
    if channel.get("enabled", True) is False:
        return None
    value = number_value(str(channel.get("number") or ""))
    if value is None:
        return None
    from app.guide import output as _output
    for lineup in cfg["lineups"]:
        if not _sends_own_numbers(lineup, cfg):
            continue
        if channel["id"] not in lineup["channels"] or not game_trigger(lineup["id"]):
            continue
        try:
            if channel["id"] not in {ch["id"] for ch in _output.listed_channels(cfg, lineup["id"])}:
                continue
            held = {number_value(str(n)) for _ch, n, _nm in _output.games(cfg, lineup)}
        except Exception:  # noqa: BLE001 - a failed lookup must not fail a save (fails open, like auto-number)
            log.warning("could not list game channels of lineup %s for a channel save", lineup["id"])
            continue
        if value in held:
            return ("game", (value, lineup), lineup)
    return None


# ---------------------------------------------------------------- request handler

class Handler(BaseHTTPRequestHandler):
    server_version = "coax"
    sys_version = ""
    protocol_version = "HTTP/1.0"

    def handle_one_request(self):
        # Before the request line and headers are read: a client stalling there must not hold this thread (and
        # its socket) forever. Streaming handlers raise the timeout through _stream_socket().
        try:
            self.connection.settimeout(REQUEST_TIMEOUT)
        except OSError:
            pass
        return super().handle_one_request()

    # Routes: (method, regex, handler name, role). Groups become string arguments. role is the least an account needs
    # (auth.ROLES), "open" (no sign-in: the path is in OPEN_PATHS too) or "machine" (any account, or the login in an
    # Xtream Codes address). At home every request is an admin, unless access.require_signin_at_home is on.
    ROUTES = [
        ("GET", r"/healthz", "h_healthz", "open"),
        ("GET", r"/logo", "h_logo", "open"),
        ("POST", r"/api/auth/login", "h_auth_login", "open"),
        ("POST", r"/api/invite/look", "h_invite_look", "open"),
        ("POST", r"/api/invite/code", "h_invite_code", "open"),
        ("POST", r"/api/invite/accept", "h_invite_accept", "open"),
        ("POST", r"/api/auth/logout", "h_auth_logout", "open"),
        ("GET", r"/api/auth/me", "h_auth_me", "open"),
        ("GET", r"/api/users", "h_users_list", "admin"),
        ("POST", r"/api/users", "h_users_add", "admin"),
        ("PUT", r"/api/users/([^/]{1,600})", "h_users_update", "admin"),   # 64 characters, up to 9 bytes each encoded
        ("DELETE", r"/api/users/([^/]{1,600})", "h_users_delete", "admin"),
        ("PUT", r"/api/users/([^/]{1,600})/role", "h_users_role", "admin"),
        ("PUT", r"/api/users/([^/]{1,600})/pin", "h_users_pin", "viewer"),   # its own; an admin any
        ("DELETE", r"/api/users/([^/]{1,600})/pin", "h_users_pin_clear", "viewer"),
        ("POST", r"/api/users/([^/]{1,600})/app-password", "h_users_app_new", "admin"),
        ("DELETE", r"/api/users/([^/]{1,600})/app-password", "h_users_app_revoke", "admin"),
        ("POST", r"/api/users/([^/]{1,600})/profiles", "h_users_profile_add", "admin"),
        ("PUT", r"/api/users/([^/]{1,600})/profiles/([A-Za-z0-9_]+)", "h_users_profile_update", "admin"),
        ("DELETE", r"/api/users/([^/]{1,600})/profiles/([A-Za-z0-9_]+)", "h_users_profile_delete", "admin"),
        ("GET", r"/api/invites", "h_invites_list", "admin"),
        ("POST", r"/api/invites", "h_invites_add", "admin"),
        ("DELETE", r"/api/invites/([0-9a-f]{12})", "h_invites_revoke", "admin"),
        ("POST", r"/api/invites/([0-9a-f]{12})/email", "h_invites_email", "admin"),
        ("GET", r"/api/devices", "h_devices_list", "viewer"),
        ("PUT", r"/api/devices/([A-Za-z0-9]+)", "h_devices_rename", "viewer"),
        ("DELETE", r"/api/devices/([A-Za-z0-9]+)", "h_devices_revoke", "viewer"),   # its own; an admin any
        ("GET", r"/api/welcome", "h_welcome", "viewer"),
        ("GET", r"/client/v1/server", "h_client_server", "open"),
        ("POST", r"/client/v1/login", "h_client_login", "open"),
        ("POST", r"/client/v1/logout", "h_client_logout", "viewer"),
        ("GET", r"/client/v1/me", "h_client_me", "viewer"),
        ("PUT", r"/client/v1/me", "h_client_me_update", "viewer"),
        ("PUT", r"/client/v1/me/password", "h_client_me_password", "viewer"),
        ("POST", r"/client/v1/me/app-password", "h_client_app_password", "viewer"),
        ("DELETE", r"/client/v1/me/app-password", "h_client_app_password_revoke", "viewer"),   # its own
        ("GET", r"/client/v1/profiles", "h_client_profiles", "viewer"),
        ("POST", r"/client/v1/profiles/select", "h_client_profiles_select", "viewer"),
        ("POST", r"/client/v1/profiles", "h_client_profile_add", "viewer"),
        ("PUT", r"/client/v1/profiles/([A-Za-z0-9_]+)", "h_client_profile_update", "viewer"),
        ("DELETE", r"/client/v1/profiles/([A-Za-z0-9_]+)", "h_client_profile_delete", "viewer"),
        ("GET", r"/client/v1/favorites", "h_client_favorites", "viewer"),
        ("POST", r"/client/v1/favorites", "h_client_favorites_change", "viewer"),
        ("GET", r"/client/v1/notifications", "h_client_notes", "viewer"),
        ("POST", r"/client/v1/notifications/read", "h_client_notes_read", "viewer"),
        ("POST", r"/client/v1/notifications/clear", "h_client_notes_clear", "viewer"),
        ("POST", r"/client/v1/notifications/([0-9]+)/dismiss", "h_client_note_dismiss", "viewer"),
        ("POST", r"/client/v1/notifications/([0-9]+)/undo", "h_client_note_undo", "manager"),
        ("POST", r"/client/v1/link/start", "h_client_link_start", "open"),
        ("POST", r"/client/v1/link/poll", "h_client_link_poll", "open"),
        ("POST", r"/client/v1/link/approve", "h_client_link_approve", "viewer"),
        ("GET", r"/client/v1/lineups", "h_client_lineups", "viewer"),
        ("GET", r"/client/v1/lineups/([A-Za-z0-9_-]+)/channels", "h_client_channels", "viewer"),
        ("GET", r"/client/v1/lineups/([A-Za-z0-9_-]+)/epg", "h_client_epg", "viewer"),
        ("GET", r"/client/v1/channels/([0-9]{1,10})/media-token", "h_client_media_token", "viewer"),
        ("POST", r"/client/v1/report/preview", "h_client_report_preview", "viewer"),
        ("POST", r"/client/v1/report", "h_client_report", "viewer"),
        ("POST", r"/client/v1/playing", "h_client_playing", "viewer"),
        ("POST", r"/client/v1/captions", "h_client_captions", "viewer"),
        ("POST", r"/client/v1/ads", "h_client_ads", "viewer"),
        ("GET", r"/client/v1/capabilities", "h_client_capabilities", "viewer"),
        ("GET", r"/client/v1/drm/([0-9]{1,10})/(fairplay|widevine)/manifest", "h_client_drm_manifest", "viewer"),
        ("GET", r"/client/v1/drm/([0-9]{1,10})/(fairplay|widevine)/manifest\.mpd", "h_client_drm_mpd", "viewer"),
        ("GET", r"/client/v1/drm/([0-9]{1,10})/(fairplay|widevine)/warp/manifest", "h_client_drm_warp", "viewer"),
        ("GET", DRM_WARP, "h_client_drm_warp_file", "viewer"),
        ("GET", DRM_WARP_UNDER, "h_client_drm_warp_file", "viewer"),
        ("GET", r"/client/v1/drm/([0-9]{1,10})/fairplay/certificate", "h_client_drm_certificate", "viewer"),
        ("POST", DRM_LICENSE, "h_client_drm_license", "viewer"),
        ("GET", r"/client/v1/recordings", "h_client_recordings", "viewer"),
        ("POST", r"/client/v1/recordings", "h_client_recordings_start", "recorder"),
        ("DELETE", r"/client/v1/recordings/([0-9a-f]{32})", "h_client_recordings_delete", "recorder"),
        ("POST", r"/client/v1/recordings/([0-9a-f]{32})/stop", "h_client_recordings_stop", "recorder"),
        ("PUT", RECORDING_POSITION, "h_client_recordings_position", "viewer"),
        ("GET", r"/client/v1/recordings/([0-9a-f]{32})/play", "h_client_recordings_play", "viewer"),
        ("GET", RECORDING_MASTER, "h_client_recordings_master", "viewer"),   # a t= or a sign-in: _played_recording
        ("GET", RECORDING_TRACK, "h_client_recordings_track", "viewer"),
        ("GET", RECORDING_FILE, "h_client_recordings_file", "viewer"),
        ("GET", r"/client/v1/recordings/([0-9a-f]{32})/fairplay/certificate", "h_client_recordings_certificate", "viewer"),
        ("POST", RECORDING_LICENSE, "h_client_recordings_license", "viewer"),
        ("GET", r"/api/audit", "h_audit", "admin"),
        ("POST", r"/api/mail/test", "h_mail_test", "admin"),
        ("GET", r"/api/tunnel", "h_tunnel_get", "admin"),
        ("PUT", r"/api/tunnel", "h_tunnel_put", "admin"),
        ("POST", r"/api/tunnel/test", "h_tunnel_test", "admin"),
        ("POST", r"/api/tunnel/connect", "h_tunnel_connect", "admin"),
        ("GET", r"/api/home-https", "h_home_https_get", "admin"),
        ("PUT", r"/api/home-https", "h_home_https_put", "admin"),
        ("GET", r"/output/m3u/([A-Za-z0-9_-]+)\.m3u", "h_output_m3u", "machine"),
        ("GET", r"/output/xmltv/([A-Za-z0-9_-]+)\.xml", "h_output_xmltv", "machine"),
        ("GET", r"/livetv/([A-Za-z0-9_-]+)\.xml", "h_livetv_xmltv", "machine"),
        ("GET", r"/livetv/([A-Za-z0-9_-]+)\.m3u", "h_livetv_m3u", "machine"),
        ("GET", r"/stream/([A-Za-z0-9-]+)\.ts", "h_stream", "machine"),
        ("GET", r"/stream/([A-Za-z0-9-]+)\.m3u8", "h_stream_master", "machine"),
        ("GET", r"/stream/([A-Za-z0-9-]+)/variant\.m3u8", "h_stream_variant", "machine"),
        ("GET", r"/stream/([A-Za-z0-9-]+)/seg/(\d+)\.ts", "h_stream_seg", "machine"),
        ("GET", r"/stream/([A-Za-z0-9-]+)/live\.m3u8", "h_stream_live", "machine"),
        ("GET", r"/stream/([A-Za-z0-9-]+)/live/(\d+)\.ts", "h_stream_live_segment", "machine"),
        ("GET", r"/stream/([A-Za-z0-9-]+)/init\.mp4", "h_stream_init", "machine"),
        ("GET", r"/stream/([A-Za-z0-9-]+)/media/(" + renditions.NAME + ")", "h_stream_media", "machine"),
        ("GET", r"/player_api\.php", "h_xc_api", "machine"),
        ("GET", r"/get\.php", "h_xc_m3u", "machine"),
        ("GET", r"/xmltv\.php", "h_xc_xmltv", "machine"),
        ("GET", XC_LIVE, "h_xc_live", "machine"),
        ("GET", r"/hdhr/([A-Za-z0-9_-]+)/?(discover\.json|lineup\.json|lineup_status\.json|device\.xml)?", "h_hdhr", "machine"),
        ("GET", HDHR_ROOT, "h_hdhr_root", "machine"),
        ("GET", r"/vod/([A-Za-z0-9_-]+)/(m|e)/([A-Za-z0-9_-]+)\.([A-Za-z0-9]{1,5})", "h_vod", "machine"),
        ("GET", r"/internal/channels/(\d+)/streams/?", "h_internal_streams", "machine"),
        ("GET", r"/internal/channels/(\d+)/?", "h_internal_channel", "machine"),
        ("GET", r"/internal/viewers/([0-9a-f]{32})", "h_internal_viewer", "machine"),
        ("GET", r"/api/config", "h_config_get", "manager"),
        ("PUT", r"/api/config", "h_config_put", "manager"),
        ("GET", r"/api/event-leagues", "h_event_leagues", "manager"),
        ("GET", r"/api/providers", "h_providers_list", "manager"),
        ("POST", r"/api/providers", "h_providers_create", "manager"),
        ("POST", r"/api/providers/test", "h_providers_test_unsaved", "manager"),
        ("POST", r"/api/providers/reorder", "h_providers_reorder", "manager"),
        ("GET", r"/api/providers/([A-Za-z0-9_-]+)", "h_provider_get", "manager"),
        ("PUT", r"/api/providers/([A-Za-z0-9_-]+)", "h_provider_update", "manager"),
        ("DELETE", r"/api/providers/([A-Za-z0-9_-]+)", "h_provider_delete", "admin"),
        ("POST", r"/api/providers/([A-Za-z0-9_-]+)/test", "h_provider_test", "manager"),
        ("POST", r"/api/providers/([A-Za-z0-9_-]+)/refresh", "h_provider_refresh", "manager"),
        ("GET", r"/api/providers/([A-Za-z0-9_-]+)/groups", "h_provider_groups", "manager"),
        ("PUT", r"/api/providers/([A-Za-z0-9_-]+)/groups", "h_provider_groups_save", "manager"),
        ("GET", r"/api/providers/([A-Za-z0-9_-]+)/sources", "h_provider_sources", "manager"),
        ("PUT", r"/api/providers/([A-Za-z0-9_-]+)/sources", "h_provider_sources_save", "manager"),
        ("GET", r"/api/providers/([A-Za-z0-9_-]+)/vod", "h_provider_vod", "manager"),
        ("PUT", r"/api/providers/([A-Za-z0-9_-]+)/vod", "h_provider_vod_save", "manager"),
        ("POST", r"/api/providers/([A-Za-z0-9_-]+)/vod/sync", "h_provider_vod_sync", "manager"),
        ("GET", r"/api/ondemand", "h_ondemand", "manager"),
        ("GET", r"/api/ondemand/titles", "h_ondemand_titles", "manager"),
        ("GET", r"/api/ondemand/draft", "h_ondemand_draft_get", "manager"),
        ("PUT", r"/api/ondemand/draft", "h_ondemand_draft_put", "manager"),
        ("POST", r"/api/ondemand/save", "h_ondemand_save", "manager"),
        ("POST", r"/api/ondemand/add-all", "h_ondemand_add_all", "manager"),
        ("POST", r"/api/ondemand/preview", "h_ondemand_preview", "manager"),
        ("GET", r"/api/catalog/streams", "h_catalog_streams", "manager"),
        ("GET", r"/api/lineupview", "h_lineup_view", "manager"),
        ("GET", r"/api/channels", "h_channels_list", "manager"),
        ("POST", r"/api/channels", "h_channels_create", "manager"),
        ("POST", r"/api/channels/bulk-add", "h_channels_bulk_add", "manager"),
        ("POST", r"/api/channels/bulk-update", "h_channels_bulk_update", "manager"),
        ("POST", r"/api/channels/bulk-delete", "h_channels_bulk_delete", "admin"),
        ("POST", r"/api/channels/reorder", "h_channels_reorder", "manager"),
        ("POST", r"/api/channels/stream-orders", "h_channels_stream_orders", "manager"),
        ("POST", r"/api/channels/auto-number", "h_channels_auto_number", "manager"),
        ("GET", r"/api/channels/(\d+)", "h_channel_get", "manager"),
        ("PUT", r"/api/channels/(\d+)", "h_channel_update", "manager"),
        ("DELETE", r"/api/channels/(\d+)", "h_channel_delete", "admin"),
        ("POST", r"/api/channels/(\d+)/streams", "h_channel_attach", "manager"),
        ("POST", r"/api/channels/(\d+)/feed", "h_channel_feed", "manager"),
        ("POST", r"/api/channels/(\d+)/switch", "h_channel_switch", "manager"),
        ("POST", r"/api/channels/(\d+)/unblock", "h_channel_unblock", "manager"),
        ("POST", r"/api/status/stop", "h_status_stop", "manager"),
        ("GET", r"/api/dvr/monitor", "h_dvrmon_get", "manager"),
        ("POST", r"/api/dvr/monitor/stop", "h_dvrmon_stop", "manager"),
        ("POST", r"/api/dvr/jobs/(stop|skip|unskip|cancel)", "h_dvrmon_job", "admin"),
        ("GET", r"/api/dvr/history", "h_dvrmon_history", "manager"),
        ("GET", r"/api/dvr/art/(logo|file|airing|job)/([\w.-]{1,64})", "h_dvrmon_art", "manager"),
        ("GET", r"/api/dvr/backups", "h_dvradm_backups", "manager"),
        ("GET", r"/api/dvr/clients", "h_dvradm_clients", "manager"),
        ("GET", r"/api/dvr/clients/([^/]{1,128})/settings", "h_dvradm_client_settings", "manager"),
        ("GET", r"/api/dvr/trash", "h_dvradm_trash", "manager"),
        ("GET", r"/api/dvr/missing", "h_dvradm_missing", "manager"),
        ("GET", r"/api/dvr/frames", "h_dvradm_frames", "manager"),
        ("POST", r"/api/dvr/maintenance/([a-z-]+)", "h_dvradm_maintenance", "admin"),
        ("POST", r"/api/dvr/clients/(rename|remove|setting|copy|reset|sidebar|channelcollections)", "h_dvradm_client_op", "admin"),
        ("POST", r"/api/dvr/backups/create", "h_dvradm_backup_create", "admin"),
        ("GET", r"/api/dvr/backups/download", "h_dvradm_backup_download", "admin"),
        ("POST", r"/api/dvr/backups/delete", "h_dvradm_backup_delete", "admin"),
        ("POST", r"/api/dvr/backups/restore", "h_dvradm_backup_restore", "admin"),
        ("POST", r"/api/dvr/backups/restore/upload", "h_dvradm_backup_upload", "admin"),
        ("POST", r"/api/egress/test", "h_egress_test", "admin"),
        ("POST", r"/api/egress/endpoint/test", "h_egress_endpoint_test", "admin"),
        ("POST", r"/api/egress/apply", "h_egress_apply", "admin"),
        ("GET", r"/api/egress", "h_egress_get", "manager"),
        ("GET", r"/api/guide", "h_guide", "viewer"),
        ("GET", r"/api/guide/sources", "h_guide_sources", "viewer"),
        ("GET", r"/api/guide/plex", "h_guide_plex", "viewer"),
        ("GET", r"/api/guide/zap2it", "h_guide_zap2it", "manager"),
        ("GET", r"/api/guide/zap2it/providers", "h_guide_zap2it_providers", "manager"),
        ("GET", r"/api/guide/grid", "h_guide_grid", "viewer"),
        ("GET", r"/api/guide/airings", "h_guide_airings", "viewer"),
        ("GET", r"/api/guide/airing", "h_guide_airing", "viewer"),
        ("GET", r"/api/guide/watch", "h_guide_watch", "viewer"),
        ("GET", r"/api/guide/add", "h_guide_add_options", "viewer"),
        ("POST", r"/api/guide/add", "h_guide_add", "manager"),
        ("GET", r"/api/guide/backup-targets", "h_guide_backup_targets", "viewer"),
        ("GET", r"/api/sports", "h_sports", "manager"),
        ("GET", r"/api/sports/league", "h_sports_league", "manager"),
        ("GET", r"/api/sports/team", "h_sports_team", "manager"),
        ("GET", r"/api/sports/search", "h_sports_search", "manager"),
        ("GET", r"/api/sports/day", "h_sports_day", "manager"),
        ("GET", r"/api/sports/browse", "h_sports_browse", "manager"),
        ("GET", r"/api/sports/filter", "h_sports_filter", "manager"),
        ("POST", r"/api/sports/filter", "h_sports_filter_save", "manager"),
        ("POST", r"/api/sports/limit", "h_sports_limit", "manager"),
        ("POST", r"/api/sports/pin", "h_sports_pin", "manager"),
        ("POST", r"/api/sports/guide", "h_sports_guide", "manager"),
        ("POST", r"/api/sports/record", "h_sports_record", "manager"),
        ("GET", r"/api/watch", "h_watch", "viewer"),
        ("GET", r"/api/watch\.m3u", "h_watch_m3u", "viewer"),
        ("GET", r"/api/watch/([A-Za-z0-9-]{8,40})", "h_watch_status", "viewer"),
        ("POST", r"/api/watch/([A-Za-z0-9-]{8,40})/stop", "h_watch_stop", "viewer"),
        ("GET", r"/api/gracenote/search", "h_gracenote_search", "manager"),
        ("GET", r"/api/gracenote/tv-lineups", "h_gracenote_tv_lineups", "manager"),
        ("GET", r"/api/gracenote/suggest", "h_gracenote_suggest", "manager"),
        ("POST", r"/api/gracenote/bulk-suggest", "h_gracenote_bulk_suggest", "manager"),
        ("GET", r"/api/xmltv/ids", "h_xmltv_ids", "manager"),
        ("GET", r"/api/xmltv/sources", "h_xmltv_sources_list", "manager"),
        ("POST", r"/api/xmltv/sources", "h_xmltv_sources_create", "manager"),
        ("PUT", r"/api/xmltv/sources/([A-Za-z0-9_-]+)", "h_xmltv_source_update", "manager"),
        ("DELETE", r"/api/xmltv/sources/([A-Za-z0-9_-]+)", "h_xmltv_source_delete", "admin"),
        ("POST", r"/api/automatch/start", "h_automatch_start", "manager"),
        ("GET", r"/api/automatch/job", "h_automatch_job", "manager"),
        ("GET", r"/api/suggestions", "h_suggestions_get", "manager"),
        ("PUT", r"/api/suggestions", "h_suggestions_put", "manager"),
        ("POST", r"/api/channels/apply", "h_channels_apply", "manager"),
        ("GET", r"/api/lineups", "h_lineups_list", "manager"),
        ("POST", r"/api/lineups", "h_lineups_create", "manager"),
        ("PUT", r"/api/lineups/([A-Za-z0-9_-]+)", "h_lineup_update", "manager"),
        ("DELETE", r"/api/lineups/([A-Za-z0-9_-]+)", "h_lineup_delete", "admin"),
        ("GET", r"/api/lineups/([A-Za-z0-9_-]+)/dvr", "h_lineup_dvr_status", "manager"),
        ("POST", r"/api/lineups/([A-Za-z0-9_-]+)/dvr", "h_lineup_dvr_add", "manager"),
        ("POST", r"/api/lineups/([A-Za-z0-9_-]+)/dvr/sync", "h_lineup_dvr_sync", "manager"),
        ("GET", r"/api/lineups/([A-Za-z0-9_-]+)/jellyfin", "h_lineup_jellyfin_status", "manager"),
        ("POST", r"/api/lineups/([A-Za-z0-9_-]+)/jellyfin", "h_lineup_jellyfin_add", "manager"),
        ("POST", r"/api/lineups/([A-Za-z0-9_-]+)/jellyfin/sync", "h_lineup_jellyfin_sync", "manager"),
        ("POST", r"/api/lineups/([A-Za-z0-9_-]+)/jellyfin/remove", "h_lineup_jellyfin_remove", "admin"),
        ("GET", r"/api/lineups/([A-Za-z0-9_-]+)/emby", "h_lineup_emby_status", "manager"),
        ("POST", r"/api/lineups/([A-Za-z0-9_-]+)/emby", "h_lineup_emby_add", "manager"),
        ("POST", r"/api/lineups/([A-Za-z0-9_-]+)/emby/sync", "h_lineup_emby_sync", "manager"),
        ("POST", r"/api/lineups/([A-Za-z0-9_-]+)/emby/remove", "h_lineup_emby_remove", "admin"),
        ("POST", r"/api/jellyfin/live/sync", "h_jellyfin_live_sync", "manager"),
        ("POST", r"/api/emby/live/sync", "h_emby_live_sync", "manager"),
        ("GET", r"/api/lineups/([A-Za-z0-9_-]+)/collections", "h_lineup_collections", "manager"),
        ("GET", r"/api/lineups/([A-Za-z0-9_-]+)/match", "h_lineup_match", "manager"),
        ("POST", r"/api/lineups/([A-Za-z0-9_-]+)/match", "h_lineup_match_start", "manager"),
        ("POST", r"/api/lineups/([A-Za-z0-9_-]+)/collections", "h_lineup_collection_set", "manager"),
        ("POST", r"/api/collections/mode", "h_collection_mode", "manager"),
        ("GET", r"/api/status", "h_status", "manager"),
        ("GET", r"/api/network", "h_network", "manager"),
        ("GET", r"/api/version", "h_version", "viewer"),
        ("GET", r"/api/plex/status", "h_plex_status", "manager"),
        ("POST", r"/api/plex/connect", "h_plex_connect", "admin"),
        ("GET", r"/api/plex/connect/([A-Za-z0-9_-]+)", "h_plex_connect_poll", "admin"),
        ("POST", r"/api/plex/disconnect", "h_plex_disconnect", "admin"),
        ("GET", r"/api/jellyfin/status", "h_jellyfin_status", "manager"),
        ("POST", r"/api/jellyfin/sync", "h_jellyfin_sync", "manager"),
        ("POST", r"/api/jellyfin/connect", "h_jellyfin_connect", "admin"),
        ("GET", r"/api/jellyfin/connect/([A-Za-z0-9_-]+)", "h_jellyfin_connect_poll", "admin"),
        ("POST", r"/api/jellyfin/disconnect", "h_jellyfin_disconnect", "admin"),
        ("POST", r"/api/jellyfin/check", "h_jellyfin_check", "manager"),
        ("POST", r"/api/jellyfin/remove", "h_jellyfin_remove", "admin"),
        ("GET", r"/api/emby/status", "h_emby_status", "manager"),
        ("POST", r"/api/emby/sync", "h_emby_sync", "manager"),
        ("POST", r"/api/emby/check", "h_emby_check", "manager"),
        ("POST", r"/api/emby/remove", "h_emby_remove", "admin"),
        ("GET", r"/api/languages", "h_languages", "viewer"),
        ("GET", r"/api/notifications", "h_notes", "manager"),
        ("POST", r"/api/notifications", "h_note_send", "admin"),
        ("DELETE", r"/api/notifications/([0-9]+)", "h_note_delete", "admin"),
        ("POST", r"/api/notifications/read", "h_notes_read", "manager"),
        ("POST", r"/api/notifications/clear", "h_notes_clear", "manager"),
        ("POST", r"/api/notifications/([0-9]+)/dismiss", "h_note_dismiss", "manager"),
        ("POST", r"/api/notifications/([0-9]+)/undo", "h_note_undo", "manager"),
        ("GET", r"/api/backups", "h_backups", "manager"),
        ("POST", r"/api/backups", "h_backup_create", "manager"),
        ("POST", r"/api/backups/(config-[0-9A-Za-z.-]+\.(?:json|tar\.gz))/restore", "h_backup_restore", "admin"),
        ("GET", r"/api/backups/(config-[0-9A-Za-z.-]+\.(?:json|tar\.gz))", "h_backup_download", "admin"),
        ("DELETE", r"/api/backups/(config-[0-9A-Za-z.-]+\.(?:json|tar\.gz))", "h_backup_delete", "admin"),
        ("GET", r"/api/log/download", "h_log_download", "admin"),
        ("GET", r"/api/log", "h_log", "manager"),
        ("POST", r"/api/report", "h_report", "manager"),
        ("GET", r"/api/reports", "h_reports", "manager"),
        ("GET", r"/api/reports/([0-9a-f]{32})", "h_reports_get", "manager"),
        ("POST", r"/api/reports/([0-9a-f]{32})/posted", "h_reports_posted", "manager"),
        ("DELETE", r"/api/reports/([0-9a-f]{32})", "h_reports_delete", "admin"),
    ]
    COMPILED = [(m, re.compile("^" + p + "$"), n, role[0] if role else None) for m, p, n, *role in ROUTES]

    @property
    def app(self):
        return self.server.app

    def log_message(self, fmt, *args):
        log.debug("%s %s", self.address_string(), fmt % args)

    def parse_request(self):
        ok = super().parse_request()
        if ok and self.server.tunnel:
            # Behind the tunnel the socket is cloudflared's; CF-Connecting-IP is the visitor (only cloudflared can
            # reach this port), so Status, Watch, on demand and the audit all see the real address.
            real = (self.headers.get("CF-Connecting-IP") or "").strip()
            try:
                self.client_address = (str(ipaddress.ip_address(real)), self.client_address[1])
            except ValueError:
                pass
        return ok

    def send_response(self, code, message=None):
        self.status_sent = code
        super().send_response(code, message)

    def _identify(self):
        """Who is asking: a device by its token, local (LAN, Tailscale or loopback on the main port with a home Host
        and no X-Forwarded-For or X-Real-IP) or a signed-in account. Sets self.user (the user's name, None when not signed in), self.account (its
        Users.get record, None without one), self.profile (the open one), self.role (auth.ROLES), self.device
        (None without a token), self.via, self.trusted (at home, let in without a sign-in) and self.media_token (a
        valid t= of this address, or "")."""
        if self.server.tunnel:
            self.via = "tunnel"
        elif authmod.is_local_ip(self.client_address[0]) and self._home_host() \
                and not (self.headers.get("X-Forwarded-For") or self.headers.get("X-Real-IP")):
            # A proxy in front of 7780 would make every visitor look like the proxy's LAN address:
            # forwarded-for/real-ip headers mean the peer is not the visitor, so fail closed to a
            # signed-in account instead of granting local admin to whoever the proxy forwards.
            self.via = "local"
        else:
            self.via = "remote"
        media = self._media_device()
        scheme, _, token = (self.headers.get("Authorization") or "").strip().partition(" ")
        if scheme.lower() == "bearer":   # before home's trust: a viewer's device is a viewer at home too
            device = self.app.devices.lookup(token.strip())
            account = self.app.users.get(device["user"]) if device else None
            # Unknown, revoked, its profile deleted, or its user gone or blocked: never a fall back to local or the cookie.
            if account is None or account["blocked"] or self._profile_gone(account, device["profile"]):
                self.close_connection = True   # the body is left unread
                raise ApiError(401, "this device is not signed in")
            self._set_account(account, device["profile"])
            self.role, self.device = self._device_role(account, self.profile, device), device
            return
        if media:
            device, account = media
            self._set_account(account, device["profile"])
            self.role, self.device = "viewer", device
            return
        if self.query.get("t") and self._recording_media():   # at home too: a player has to learn that it ended
            self.close_connection = True   # the body is left unread
            raise ApiError(401, "this address has ended, load the recording again")
        if self.via == "local" and not self._home_signs_in():
            self.user, self.role, self.trusted = "local", "admin", True
            return
        account = self._cookie_account()
        if account:
            self._set_account(account)
            self.role = account["role"]

    def _cookie_account(self):
        """The account of the browser's session cookie, or None. At home without a sign-in too."""
        user = self.app.sessions.user_for(self._cookie(authmod.COOKIE))
        account = self.app.users.get(user) if user else None
        # A session whose account is gone (deleted while it signed in) or blocked is no session.
        return account if account and not account["blocked"] and not account["default"] else None

    def _as_cookie_account(self):
        """For the welcome page's calls: act for the browser's account, where home would act for the default user.
        A device keeps to what its token may do."""
        account = None if self.device else self._cookie_account()
        if account:
            self._set_account(account)
            self.role, self.trusted = account["role"], False

    # -- what the request's user may list and play (app/access.py). A request without an account, at home, has no filter.

    def _filtered(self):
        return self.account is not None and not accessmod.unfiltered(self.account, self.profile)

    def _shared(self, cfg):
        """(config channel ids, ids of the lineups to list, ids of those with their game channels), or None for no
        filter. A source-only slot or team channel is shared with nobody who is filtered."""
        if not self._filtered():
            return None
        output = lazy("app.guide.output")
        hidden = {str(c.get("id")) for c in cfg.get("channels") or [] if output.source_only(cfg, c)}
        view = dict(cfg, channels=[c for c in cfg.get("channels") or [] if str(c.get("id")) not in hidden],
                    lineups=[dict(lu, channels=[c for c in lu.get("channels") or [] if str(c) not in hidden])
                             for lu in cfg.get("lineups") or []])
        games = {lu.get("id") for lu in cfg.get("lineups") or []
                 if accessmod.games_shared(self.account, self.profile, lu.get("id")) and output.games(cfg, lu)}
        return (accessmod.channels(view, self.account, self.profile),
                accessmod.lineup_ids(view, self.account, self.profile) | games, games)

    def _allowed(self, cfg=None):
        """The channel uids (pvr.channel_uid, as str) this request may list and play, or None for no filter."""
        cfg = cfg or self.app.store.get()
        shared = self._shared(cfg)
        if shared is None:
            return None
        channels, _listed, games = shared
        output, pvr = lazy("app.guide.output"), lazy("app.pvr")
        return channels | {str(pvr.channel_uid(ch, output)) for lu in cfg.get("lineups") or [] if lu.get("id") in games
                           for ch, _number, _name in output.games(cfg, lu)}

    def _need_channel(self, channel_id):
        """403 unless this request may play the channel with this uid (a config channel's id, a game channel's
        reserved one). Only that channel is looked at: a player asks this for every segment."""
        if self._filtered() and not self._may_play(channel_id):
            self.close_connection = True   # a body may be left unread
            raise ApiError(403, "This channel is not shared with you.")

    def _may_play(self, channel_id):
        """_need_channel's rule, for a filtered request."""
        cfg, output, uid = self.app.store.get(), lazy("app.guide.output"), int(channel_id)
        if uid > lazy("app.pvr").GAME_UID_BASE:   # any game channel: its lineups decide, as output.games does
            ok = any(accessmod.games_shared(self.account, self.profile, lu.get("id")) and output.carries_games(lu)
                     and not output.lineup_direct_hls(cfg, lu.get("id")) for lu in cfg.get("lineups") or [])
        else:
            ch = next((c for c in cfg.get("channels") or [] if str(c.get("id")) == str(uid)), None)
            ok = ch is not None and accessmod.may_play(cfg, self.account, self.profile, uid) \
                and not output.source_only(cfg, ch)
        return ok

    def _need_stream(self, uuid):
        """_need_channel for a /stream/ address. An unknown uuid is left to the handler's own answer."""
        if not self._filtered():
            return
        ch = next((c for c in self.app.store.get().get("channels") or [] if str(c.get("uuid")) == uuid), None)
        game = re.fullmatch(r"game-([0-9]{1,9})", uuid)
        if ch is not None:
            self._need_channel(ch["id"])
        elif game:
            self._need_channel(lazy("app.pvr").GAME_UID_BASE + int(game.group(1)))

    def _shared_config(self, cfg):
        """cfg with only the channels this request may see and the lineups it may list, for a page that reads a
        config; cfg itself without a filter."""
        allowed = self._allowed(cfg)
        if allowed is None:
            return cfg
        listed = self._shared(cfg)[1]
        return dict(cfg, channels=[c for c in cfg.get("channels") or [] if str(c.get("id")) in allowed],
                    lineups=[dict(lu, channels=[c for c in lu.get("channels") or [] if str(c) in allowed])
                             for lu in cfg.get("lineups") or [] if lu.get("id") in listed])

    def _guide_keep(self):
        """None without a filter, else whether a Guide row is this request's. A provider's stream and a Channels DVR
        channel are no channel of coax's, so they are a manager's only; a cut channel is nobody's."""
        allowed = self._allowed()
        if allowed is None:
            return None
        manager = authmod.role_at_least(self.role, "manager")
        return lambda row: (manager or row.kind == "coax") and (row.channel_id is None or str(row.channel_id) in allowed)

    def _need_row(self, key):
        """403 for a Guide row that is not this request's. An unknown row is left to the handler's own answer."""
        keep = self._guide_keep()
        row = keep and self.app.browser.row(key)
        if row is not None and keep and not keep(row):
            raise ApiError(403, "This channel is not shared with you.")

    def _need_guide_stream(self):
        """_need_row for the Add dialog's stream. A manager's tools name channels anyway."""
        if not authmod.role_at_least(self.role, "manager"):
            self._need_row("s:%s/%s" % (self.query.get("provider"), self.query.get("stream_id")))

    def _set_account(self, account, profile_id=None):
        """The request is this user's, on this profile (the owner one for None)."""
        self.account, self.user = account, account["name"]
        # From the record _profile_gone just checked: read again, one deleted meanwhile would answer as the main one.
        self.profile = next(p for p in account["profiles"]
                            if (p["owner"] if profile_id is None else p["id"] == profile_id))

    @staticmethod
    def _profile_gone(account, pid):
        """True for a profile since deleted. The owner one in its place could give more, so such a device is signed out.
        None: a device from before profiles, on the owner one."""
        return pid is not None and all(p["id"] != pid for p in account["profiles"])

    def _pin_lifted(self, device):
        """True while the device's profile was opened with the PIN it has now."""
        if not device["pin"]:
            return False
        profile = self.app.users.profile(device["user"], device.get("profile"))
        return bool(profile) and device["pin"] == self.app.users.pin_mark(device["user"], profile["id"])

    def _device_role(self, account, profile, device):
        """What the device may do for this user on this profile."""
        return accessmod.role(account, profile, device["cap"], self._pin_lifted(device), device.get("top"))

    def _recording_media(self):
        """The id of the recording whose playlist or file this address is, or None."""
        path = urllib.parse.urlsplit(self.path).path
        at = next(filter(None, (re.fullmatch(p, path) for p in (RECORDING_MASTER, RECORDING_TRACK, RECORDING_FILE))), None)
        return at.group(1) if at else None

    def _media_device(self):
        """(device, its user) of the t= this stream or recording address carries, or None. One that is not valid counts as
        none, so at home the stream plays on as for any machine. A valid one whose user is gone or blocked is refused."""
        path = urllib.parse.urlsplit(self.path).path
        at, mpd = re.fullmatch(MEDIA_PATH, path), next(filter(None, (re.fullmatch(p, path) for p in (DRM_MPD, DRM_WARP, DRM_WARP_UNDER))), None)
        media = at.group(1) if at else "drm/" + mpd.group(1) if mpd else self._recording_media()
        token = self.query.get("t")
        if not media or not token or self.command not in ("GET", "HEAD"):
            return None
        found = clientapi.media_device(self.app.identity["key"], token, media, "" if at or mpd else clientapi.RECORDING)
        device = found and next((d for d in self.app.devices.list() if d["id"] == found[0]), None)
        if not device or not self.app.media_uses.allow(token, found[1]):
            return None
        account = self.app.users.get(device["user"])
        if account and self._profile_gone(account, device["profile"]):
            return None   # as a revoked device's
        if not account or account["blocked"] or not authmod.role_at_least(account["role"], "viewer"):
            self.close_connection = True
            raise ApiError(403, "This channel is not shared with you.")
        self.media_token = token
        return device, account

    def _home_host(self):
        """False when the Host is a name a page on another site can point at this address (DNS rebinding): its
        browser is then at home and the page would be the admin. Home names cannot be made to do that: an address,
        a name without a dot or under a suffix that is never public, and the Base URL's own name."""
        try:
            host = (urllib.parse.urlsplit("//" + (self.headers.get("Host") or "")).hostname or "").rstrip(".").lower()
        except ValueError:
            return False
        if "." not in host or host.endswith(HOME_SUFFIXES):   # no Host at all: not a browser
            return True
        try:
            ipaddress.ip_address(host)
            return True
        except ValueError:
            pass
        cfg = self.app.store.get()
        if self.server.tls and host == (cfg.get("home_https") or {}).get("hostname"):
            return True
        base = (cfg.get("server") or {}).get("base_url") or ""
        try:
            if host == (urllib.parse.urlsplit(base).hostname or "").rstrip(".").lower():
                return True
            now = time.monotonic()
            if now >= self.app.home_host_warning:
                self.app.home_host_warning = now + 300
                log.warning("Unrecognized home hostname. Sign in or use the address in Settings > Base URL.")
            return False
        except ValueError:
            return False

    def _home_signs_in(self):
        """True when this request needs a sign-in on the home network too (Settings > Access)."""
        # No accounts (users.json lost or not made yet): nobody could sign in to add one, so home stays open. A file
        # that cannot be read is not that: open, it would make everybody at home an admin.
        if not (self.app.store.get().get("access") or {}).get("require_signin_at_home") or self.app.users.none_made():
            return False
        path = urllib.parse.urlsplit(self.path).path
        # Also as the file server will read it: "/stream/../index.html" is the web UI.
        machine = path.startswith(MACHINE_PREFIXES) and posixpath.normpath(
            urllib.parse.unquote(path)).startswith(MACHINE_PREFIXES)
        return not (machine or path in XC_PATHS or re.fullmatch(XC_LIVE, path) or re.fullmatch(HDHR_ROOT, path))

    def _check_role(self, name, need):
        """Refuse a request below the matched route's role, before its handler runs."""
        if need not in authmod.ROLES + ("open", "machine"):
            log.error("no role on the route of %s: refused", name)   # never the path: it can hold a login
            self.close_connection = True   # the body is left unread
            raise ApiError(500, "internal error")
        if need == "open" or (need == "machine" and self.user is None):   # Xtream Codes: its handler checks the login
            return
        if not authmod.role_at_least(self.role, "viewer" if need == "machine" else need):
            self.close_connection = True
            raise ApiError(403, "your account cannot do this")

    @property
    def is_admin(self):
        return authmod.role_at_least(self.role, "admin")

    def _named(self, answer):
        """An answer with names of streams and channels in it, as this caller sees them."""
        return answer if self.is_admin else hide_names(lazy("app.guide").Logins(self.app.store.get()), answer)

    def _group_label(self):
        """What gives a provider group's name as this caller sees it (group_label)."""
        if self.is_admin:
            return str
        logins, key = lazy("app.guide").Logins(self.app.store.get()), self.app.identity["key"]
        return lambda name: group_label(logins, key, name)

    def _group_name(self, provider_id):
        """The other way around: what gives the real name of a group this caller names by its label. Not to be made
        while the config is locked: it reads the catalog."""
        if self.is_admin:
            return str
        names = []
        provider = next((p for p in self.app.store.get()["providers"] if p["id"] == provider_id), {})
        entry = self.app.catalogs.get(provider_id) if provider else None
        rename_groups(copy.deepcopy(provider), lambda g: names.append(g) or g)   # the names it holds
        if entry:
            names += [*(entry["catalog"].get("groups") or []), *entry["group_counts"]]
        if provider:
            from app.providers import vod as vodcat
            listed = vodcat.summary(provider_id) or {}
            names += [g["name"] for kind in ("movies", "series") for g in listed.get(kind) or []]
        return self._real_name(names, "the provider's groups have changed: reload the page")

    def _collection_group(self):
        """The same for a group of the lineups, which a Channel collection is made of: the groups of the channels."""
        if self.is_admin:
            return str
        cfg = self.app.store.get()
        names = [*(c.get("group") or "" for c in cfg["channels"]), *(cfg.get("dvr_collections") or {}),
                 *(g for l in cfg["lineups"] for key in ("collections", "collections_off") for g in l.get(key) or [])]
        return self._real_name(names, "the lineup's groups have changed: reload the page")

    def _real_name(self, names, gone):
        """What gives the one of these names a label stands for (group_label)."""
        label_of = self._group_label()
        real = {label_of(g): g for g in names}

        def name(label):
            if label not in real and HIDDEN_GROUP.search(label):   # never saved as a name: the real one would be lost
                raise ApiError(409, gone)
            return real.get(label, label)
        return name

    def _cookie(self, name):
        # Split by hand: SimpleCookie silently stops at the first value it dislikes (JSON, a space), which would
        # drop coax_session behind another site's cookie on the same domain.
        for part in (self.headers.get("Cookie") or "").split(";"):
            key, sep, value = part.strip().partition("=")
            if sep and key == name:
                return value.strip().strip('"') or None
        return None

    def _session_cookie(self, token):
        # Secure also behind the user's own HTTPS proxy. A made-up header only gives a cookie its sender's browser drops.
        https = self.server.tunnel or self.server.tls or (self.headers.get("X-Forwarded-Proto") or "").strip().lower() == "https"
        return "%s=%s; Path=/; Max-Age=%d; HttpOnly; SameSite=Lax%s" % (
            authmod.COOKIE, token, authmod.SESSION_DAYS * 86400, "; Secure" if https else "")

    def _audit(self, event, **fields):
        audit.record(self.app.store.data_dir, event, self.user or "-", self.client_address[0], self.via, **fields)

    # -- dispatch
    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    def _dispatch(self, method):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        self.query = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}
        is_api = path.startswith(("/api/", "/client/"))
        self.user, self.role, self.device, self.via, self.status_sent, routed = None, None, None, "local", None, False
        self.trusted, self.media_token, self.account, self.profile = False, "", None, None
        try:
            self.connection.settimeout(REQUEST_TIMEOUT)   # streaming handlers raise it via _stream_socket()
        except OSError:
            pass
        try:
            self._identify()
            stream = re.fullmatch(MEDIA_PATH, path)
            if stream:   # every signed-in play, by token, cookie or t=; without an account nothing is held back
                self._need_stream(stream.group(1))
            # The prefix is checked on the path as the file server will read it, so "/brand/../x" is not open.
            is_open = path in OPEN_PATHS or (path.startswith(OPEN_PREFIXES) and posixpath.normpath(
                urllib.parse.unquote(path)).startswith(OPEN_PREFIXES))
            is_open = is_open or path in XC_PATHS or re.fullmatch(XC_LIVE, path) is not None
            if self.user is None and not is_open:
                if path.startswith("/tv/"):   # it leads out of that folder: there is nothing to sign in for
                    raise ApiError(404, "not found")
                if method in ("GET", "HEAD") and not is_api and not path.startswith(MACHINE_PREFIXES) \
                        and re.fullmatch(HDHR_ROOT, path) is None:
                    code = self.query.get("code", "")   # the TV's QR code opens link.html with it; no other query is kept
                    if path == "/link.html" and re.fullmatch("[A-Za-z0-9]{1,12}", code):
                        path += "?code=" + code
                    self.send_response(302)
                    self.send_header("Location", "/login.html?next=" + urllib.parse.quote(path, safe=""))
                    self.send_header("Content-Length", "0")
                    self.send_header("Cache-Control", "no-store")
                    return self.end_headers()
                raise ApiError(401, "sign in first")
            if method in ("POST", "PUT", "DELETE") and not self.device:   # no other site's page can send a token
                self._refuse_cross_site()
            lookup = "GET" if method == "HEAD" else method
            path_matched = False
            for route_method, pattern, name, role in self.COMPILED:
                match = pattern.match(path)
                if not match:
                    continue
                path_matched = True
                if route_method != lookup:
                    continue
                # Not trusted: a signed-in visitor through a proxy on coax's own host. The engines send no sign-in.
                if path.startswith("/internal/") and (not self.trusted or self.server.tunnel or
                                                      self.client_address[0] not in LOCAL_ADDRESSES):
                    raise ApiError(403, "internal API is only available from 127.0.0.1")
                routed = method in ("POST", "PUT", "DELETE") and path not in AUTH_EVENTS \
                    and not re.fullmatch(KEY_REQUEST, path) and not re.fullmatch(RECORDING_POSITION, path) \
                    and not re.fullmatch(NOTE_MARKS, path) \
                    and path not in ("/client/v1/report/preview", "/client/v1/playing", "/client/v1/captions", "/client/v1/ads",
                                     "/client/v1/favorites")
                self._check_role(name, role)
                # The HLS routes too: their GET tunes a line (hub.hls_session) and holds it until the idle reaper.
                hls_head = {"h_stream_master": "application/vnd.apple.mpegurl",
                            "h_stream_variant": "application/vnd.apple.mpegurl", "h_stream_seg": "video/mp2t",
                            "h_stream_live": "application/vnd.apple.mpegurl", "h_stream_live_segment": "video/mp2t",
                            "h_stream_init": "video/mp4", "h_stream_media": renditions.TYPES.get(path.rpartition(".")[2])}
                if method == "HEAD" and (name == "h_stream" or name in hls_head):
                    uuid = match.group(1)
                    cfg_now = self.app.store.get()
                    ok = any(str(c.get("uuid")) == uuid and c.get("enabled", True)
                             for c in cfg_now.get("channels") or [])
                    if not ok:   # a live game channel (uuid game-<n>) is stored outside cfg["channels"]
                        try:
                            ok = lazy("app.sports.channels").find(cfg_now, uuid=uuid) is not None
                        except Exception:  # noqa: BLE001 - metadata only; never reserve a line for a HEAD
                            ok = False
                    if not ok:
                        raise ApiError(503, "channel unavailable")
                    return self._send_bytes(200, b"", hls_head.get(name, "video/mp2t"), head_only=True)
                result = getattr(self, name)(*match.groups())
                if result is not None:
                    self._send_json(200, result)
                return
            if path_matched:
                raise ApiError(405, "method %s not allowed for %s" % (method, path))
            if is_api or path.startswith("/internal/"):
                raise not_found("no such API route: %s %s" % (method, path))
            if method in ("GET", "HEAD"):
                serve = self._serve_page if path == "/tv" or path.startswith("/tv/") else self._serve_static
                return serve(path, head_only=(method == "HEAD"))
            raise ApiError(405, "method not allowed")
        except ApiError as exc:
            if exc.data and is_api:
                self._send_json(exc.status, dict(exc.data, error=exc.message))
            else:
                self._send_error(exc.status, exc.message, is_api)
        except configmod.ConfigError as exc:
            self._send_error(400, str(exc), is_api)
        except DISCONNECT_ERRORS:
            self.close_connection = True
        except Exception:  # noqa: BLE001 - one bad request never takes the server down
            # The details go to the log, which masks logins; the answer never carries them (an error's text can
            # hold a provider URL with a login in it).
            log.exception("error handling %s %s", method, path)
            try:
                self._send_error(500, "internal error", is_api)
            except DISCONNECT_ERRORS:
                pass
        finally:
            if routed:
                self._audit("change", method=method, path=path, status=self.status_sent)

    def _own_origin(self, origin):
        """True when a browser's Origin is this server: the address it asked for, or the Base URL (behind a proxy
        that changes the Host)."""
        def where(url):
            try:
                part = urllib.parse.urlsplit(url)
                return (part.hostname or "").lower(), part.port or DEFAULT_PORTS.get(part.scheme)
            except ValueError:
                return "", None
        scheme = origin.partition("://")[0].lower()
        mine = where(origin)
        if not mine[0] or scheme not in DEFAULT_PORTS:
            return False
        base = (self.app.store.get().get("server") or {}).get("base_url") or ""
        # A reverse proxy that rewrites Host names the address the browser used in X-Forwarded-Host (a page on
        # another site cannot set that header without a CORS preflight, which coax never allows).
        forwarded = (self.headers.get("X-Forwarded-Host") or "").split(",")[0].strip()
        hosts = [self.headers.get("Host") or ""] + ([forwarded] if forwarded else [])
        return mine in [where("%s://%s" % (scheme, h)) for h in hosts] + [where(base)]

    def _refuse_cross_site(self):
        """A web page anywhere can make a browser send requests here, so changes come only from coax's own page or
        from a client that is not a browser (no Origin, no Sec-Fetch-Site), and only as JSON, which a plain form
        cannot send. A page cannot set Sec-Fetch-Site; plain HTTP addresses often do not get one, so Origin decides
        then."""
        site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        origin = (self.headers.get("Origin") or "").strip()
        if site not in ("", "same-origin", "none") or (site != "same-origin" and origin and not self._own_origin(origin)):
            self.close_connection = True   # the body is left unread
            raise ApiError(403, "cross-site request refused")
        # Two routes take no JSON: POST /api/dvr/backups/restore/upload carries a form-data
        # body (a backup zip) and a DRM license call the player's raw key request, so the JSON-body
        # rule below does not apply to exactly those. The cross-site checks above still apply, everywhere.
        path = urllib.parse.urlsplit(self.path).path
        if self.command == "POST" and (path == "/api/dvr/backups/restore/upload" or re.fullmatch(KEY_REQUEST, path)):
            return
        kind = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if (self.headers.get("Content-Length") or "0").strip() != "0" and kind != "application/json":
            self.close_connection = True
            raise ApiError(415, "the request body must be application/json")

    # -- response helpers
    def _send_bytes(self, status, body, content_type, extra_headers=None, head_only=False):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if not head_only and self.command != "HEAD":
            # Chunked with a flush per chunk (RevEngine review): the request socket timeout bounds one send,
            # not the whole transfer, so a large one-shot body (lineup M3U, XC guide, backup download) to a
            # slow client keeps making progress instead of dying at REQUEST_TIMEOUT mid-body. Small bodies
            # (every ordinary API answer) still go in one write.
            if len(body) <= 256 * 1024:
                self.wfile.write(body)
            else:
                for at in range(0, len(body), 256 * 1024):
                    self.wfile.write(body[at:at + 256 * 1024])
                    self.wfile.flush()

    def _send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=True).encode("utf-8")   # ascii: a surrogate in a name/config value must not 500 the endpoint
        self._send_bytes(status, body, "application/json; charset=utf-8", {"Cache-Control": "no-store"})

    def _send_no_content(self):
        self.send_response(204)
        self.end_headers()

    def _send_error(self, status, message, as_json=True):
        if as_json:
            self._send_json(status, {"error": message})
        else:
            self._send_bytes(status, (message + "\n").encode("utf-8"), "text/plain; charset=utf-8",
                             {"Cache-Control": "no-store"})

    def _raw_body(self, limit=None):
        length = self.headers.get("Content-Length")
        if not length:
            return b""
        try:
            length = int(length)
        except ValueError:
            raise bad_request("invalid Content-Length")
        if length < 0 or length > (limit or MAX_BODY):
            raise ApiError(413, "request body is too large")
        return self.rfile.read(length)

    def _body(self, limit=None):
        raw = self._raw_body(limit)
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise bad_request("request body is not valid JSON: %s" % exc)
        return data

    def _body_object(self, limit=None):
        data = self._body(limit)
        if not isinstance(data, dict):
            raise bad_request("request body must be a JSON object")
        return data

    # -- static files
    def _serve_page(self, path, head_only=False):
        """/tv/: static files the owner put into <data folder>/tv, for anybody. Nothing else of the data folder."""
        root = os.path.join(self.app.store.data_dir, "tv")
        # No link: one to backups/ would give the backups to anybody.
        if any(part.startswith(".") for part in urllib.parse.unquote(path).split("/")) or not os.path.isdir(root) \
                or os.path.islink(root):
            raise ApiError(404, "not found")
        if path == "/tv":
            return self._send_bytes(302, b"", "text/plain", {"Location": "/tv/", "Cache-Control": "no-store"})
        self._serve_static(path[len("/tv"):], head_only, root)

    def _serve_static(self, path, head_only=False, root=WEB_DIR):
        if path in ("", "/"):
            path = "/index.html"
        relative = posixpath.normpath(urllib.parse.unquote(path)).lstrip("/")
        if relative.startswith("..") or "\x00" in relative:
            raise ApiError(404, "not found")
        own, root = root == WEB_DIR, os.path.realpath(root)
        full = os.path.realpath(os.path.join(root, relative))
        if not (full == root or full.startswith(root + os.sep)) or not os.path.isfile(full):
            raise ApiError(404, "not found")
        try:
            handle = open(full, "rb")
        except OSError:   # not readable, or gone since the check
            raise ApiError(404, "not found")
        with handle:
            self._send_static(handle, relative, own, head_only)

    def _send_static(self, handle, relative, own, head_only):
        stat = os.fstat(handle.fileno())
        etag = '"%x-%x"' % (stat.st_mtime_ns, stat.st_size)
        ext = os.path.splitext(handle.name)[1].lower()
        content_type = MIME_TYPES.get(ext, "application/octet-stream")
        if relative == "index.html" or ext == ".html":
            cache = "no-cache"
        elif own and relative.startswith("vendor/"):
            cache = "public, max-age=604800"
        else:
            cache = "no-cache"   # revalidated with the ETag; cheap and never stale after an upgrade
        headers = {"Cache-Control": cache, "ETag": etag,
                   "Last-Modified": email.utils.formatdate(stat.st_mtime, usegmt=True),
                   "X-Content-Type-Options": "nosniff"}
        if ext == ".html":   # no other site may show a page of coax in a frame and have it clicked
            headers.update({"X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'"})
        if own and relative == "invite.html":   # its address holds the invite's code
            headers["Referrer-Policy"] = "no-referrer"
        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            return
        self.send_response(200)
        for key, value in {"Content-Type": content_type, "Content-Length": str(stat.st_size), **headers}.items():
            self.send_header(key, value)
        self.end_headers()
        left = 0 if head_only else stat.st_size
        while left:   # in pieces: many slow readers of a large file must not fill the memory
            try:
                chunk = handle.read(min(left, 256 * 1024))
            except OSError:
                chunk = b""
            if not chunk:   # the file was cut short: the promised length cannot be sent
                self.close_connection = True
                return
            self.wfile.write(chunk)
            left -= len(chunk)

    # ------------------------------------------------------------ plain routes
    # -- sign-in, accounts, audit
    def _counted_body(self):
        """The body of an open request that tries a secret, counted as a failed sign-in until the caller gives it
        back."""
        # Counted before the body is read: an unauthenticated client trickling a near-16MB body
        # must hit the limit (and a small body cap) before any thread time is spent on it.
        if not self.app.fails.attempt(self.client_address[0]):   # checked and counted at once, before the slow check
            raise ApiError(429, "Too many failed sign-ins. Try again in 15 minutes.")
        return self._body_object(limit=64 * 1024)

    def _login_body(self):
        """The body of a password sign-in, counted as a failed one until _login gives it back."""
        body = self._counted_body()
        self._need_accounts()
        return body

    def _need_accounts(self):
        self._need_accounts_file()
        if self.app.users.empty():
            raise ApiError(403, "No accounts yet. Add one on the Users page from your home network.")

    def _need_accounts_file(self):
        if self.app.users.empty() and not self.app.users.none_made():
            raise ApiError(503, authmod.UNREADABLE)

    def _login(self, body, create, **fields):
        """(name, create(name)) when the password is right, else a 401. fields go into the audit log."""
        name, made = self.app.users.login(body.get("name"), body.get("password"), create)
        if not name:
            # Only a real account's name: a password typed into the name field never reaches the log.
            known = self.app.users.find_name(body.get("name"))
            self._audit("login_failed", name=known or "(unknown)", **fields)
            raise ApiError(401, "Wrong user name or password.")
        self.app.fails.refund(self.client_address[0])   # not clear(): one's own sign-in must give no new tries at another
        self.user = name
        self._audit("login", **fields)
        return name, made

    def h_auth_login(self):
        name, token = self._login(self._login_body(),
                                  lambda name: self.app.sessions.create(self.app.users.id_of(name)))
        self._send_signed_in({"user": name}, token)

    def _send_signed_in(self, data, token):
        self._send_bytes(200, json.dumps(data).encode("utf-8"), "application/json; charset=utf-8",
                         {"Cache-Control": "no-store", "Set-Cookie": self._session_cookie(token)})

    # -- accepting an invite
    def _counted_invite(self):
        """The open invite of the body's code, its counted try given back; else a 404 that stays counted."""
        code = self._counted_body().get("code")
        self._need_accounts_file()   # unreadable accounts must not cost the invite its maker
        row = self.app.invites.look(code)
        if row is not None and not self._invite_open(row):
            self.app.invites.revoke(row["id"])
            row = None
        if row is None:
            self._audit("invite_failed")
            raise not_found(INVITE_ENDED)
        self.app.fails.refund(self.client_address[0])
        return row

    def _needs_code(self, row):
        """Whether or not mail works right now: broken mail refuses the accept, it does not skip the check."""
        return bool(row["email"] and self.app.store.get()["mail"]["verify_invites"])

    def h_invite_look(self):
        row = self._counted_invite()
        verify = self._needs_code(row)
        hint = row["email"][0] + "***@" + row["email"].rpartition("@")[2] if verify else ""
        return {"name_hint": row["name_hint"], "verify": verify, "email_hint": hint}

    def h_invite_code(self):
        row = self._counted_invite()
        if not self._needs_code(row):
            raise bad_request("This invite needs no code.")
        mail = lazy("app.mail")
        block = dict(self.app.store.get()["mail"])
        if not mail.ready(block):
            raise bad_request("Email is not working on this server. Ask the person who invited you.")
        send = lambda code: mail.send(block, row["email"], "Your coax code",
                                      "Your code to accept the coax invite is %s. It works for 10 minutes." % code)
        try:
            self._users_call(self.app.invites.email_code, row["id"], None, send)
        except mail.MailError as exc:
            log.warning("invite code mail: %s", exc)
            raise bad_request(str(exc))
        return {}

    def h_invite_accept(self):
        body = self._counted_body()
        self._need_accounts_file()

        verify = self.app.store.get()["mail"]["verify_invites"]   # read before the invite's lock is taken

        def use(row):   # under the invite's lock; nothing may raise once the account is made, or the link works twice
            if not self._invite_open(row):
                return None
            if verify and row["email"] and not self.app.invites.check_email_code(row["id"], body.get("email_code")):
                raise invitesmod.WrongCode
            name = self.app.users.add(body.get("name"), body.get("password"), row["role"],
                                      grants=row["grants"], email=row["email"])
            return name, row["role"]
        try:
            made = self.app.invites.take(body.get("code"), use)
        except invitesmod.WrongCode:
            self._audit("invite_code_failed")
            raise ApiError(403, "That code is wrong.")   # stays counted with the failed sign-ins
        except ValueError as exc:
            self.app.fails.refund(self.client_address[0])   # the code was good
            raise bad_request(str(exc))
        if made is None:
            self._audit("invite_failed")
            raise not_found(INVITE_ENDED)
        self.app.fails.refund(self.client_address[0])
        self.user, role = made
        self._audit("invite_accepted", role=role)
        self._send_signed_in({"next": "/welcome.html"}, self.app.sessions.create(self.app.users.id_of(self.user)))

    def h_auth_logout(self):
        token = self._cookie(authmod.COOKIE)
        if token:   # also from home: a page signed in from outside can be open on the LAN later
            self.app.sessions.end(token)
            self._audit("logout")
        self._send_bytes(200, b"{}", "application/json; charset=utf-8", {
            "Cache-Control": "no-store", "Set-Cookie": "%s=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax" % authmod.COOKIE})

    def h_auth_me(self):
        local = self.trusted or (self.device is not None and self.via == "local")   # no browser sign-in to end or renew
        body = {"user": self.user, "role": self.role, "local": local, "accounts": not self.app.users.none_made()}
        token = self._cookie(authmod.COOKIE) if self.user and not local else None
        if not token:
            return body
        # Every page load asks this, so the browser keeps the cookie 30 days from the last visit, like the server.
        self._send_bytes(200, json.dumps(body).encode("utf-8"), "application/json; charset=utf-8",
                         {"Cache-Control": "no-store", "Set-Cookie": self._session_cookie(token)})

    def h_users_list(self):
        used = {}
        for device in self.app.devices.list():
            used.setdefault(device["user"].casefold(), []).append(device["used"])
        accounts = [dict(u, devices=len(used.get(u["id"].casefold(), ())), used=max(used.get(u["id"].casefold(), [0])))
                    for u in self.app.users.detail()]
        return {"users": self.app.users.list(), "apps": self.app.users.apps(), "accounts": accounts}

    def h_users_app_new(self, name):
        """A new app password for IPTV apps away from home, shown this once."""
        password = self._users_call(self.app.users.new_app_password, urllib.parse.unquote(name))
        return {"password": password, "apps": self.app.users.apps()}

    def h_users_app_revoke(self, name):
        self._users_call(self.app.users.revoke_app_password, urllib.parse.unquote(name))
        return {"apps": self.app.users.apps()}

    def _users_call(self, fn, *args):
        try:
            return fn(*args)
        except ValueError as exc:
            raise (not_found if "no account" in str(exc) else bad_request)(str(exc))

    def h_users_add(self):
        body = self._body_object()
        self._need_accounts_file()
        name = str(body.get("name") or "").strip()
        if name and not self.app.users.find_name(name):   # what is left of an earlier account of this name (users.json removed)
            self._sign_out(name)
        # No role sent: the least, but for the first account, which must be an admin.
        role = body.get("role", "admin" if self.app.users.none_made() else "viewer")
        self._users_call(self.app.users.add, body.get("name"), body.get("password"), role)
        return {"users": self.app.users.list()}

    def _sign_out(self, key, session=None, device=None):
        """End the account's (name or id) sessions, devices and the links it approved, but for the session token and
        device id given."""
        uid = self.app.users.id_of(key) or key   # no such user: what is left under this very key
        self.app.sessions.end_user(uid, session)
        self.app.devices.end_user(uid, device)   # before the links: from here on nothing of the account can approve one
        self.app.links.end_user(uid)
        self.app.devices.end_user(uid, device)   # again: a link collected meanwhile is one of them

    def _account_of(self, key):
        """The user with this id or name (already unquoted), else 404."""
        account = self.app.users.get(key)
        if not account:
            raise not_found("There is no account named %s." % key)
        return account

    def h_users_update(self, key):
        body = self._body_object()   # before the 404: the body is read whatever the answer
        account = self._account_of(urllib.parse.unquote(key))
        uid = account["id"]
        fields = {k: body[k] for k in ("name", "role", "grants", "blocked", "password") if k in body}
        if "grants" in fields:
            fields["grants"] = self._known_lineups(fields["grants"])
        with self.app.home_role_lock:
            self._users_call(lambda: self.app.users.update(uid, **fields))
            if "role" in fields and account["default"]:
                self.app.devices.set_home_role(uid, self.app.users.role(uid))
        if ("role" in fields or "password" in fields or fields.get("blocked")) and not account["default"]:
            self._sign_out(uid)
        if (fields.get("role", "admin") != "admin" or fields.get("blocked")) and not account["default"]:
            self.app.invites.drop_maker(uid)
        return self.h_users_list()

    def _known_lineups(self, grants):
        """grants without the lineups this config does not have: a lineup since deleted is dropped, not a reason to
        refuse the save; its id would go to the next one."""
        if isinstance(grants, dict) and isinstance(grants.get("lineups"), list):
            known = {lu["id"] for lu in self.app.store.get()["lineups"]}
            return dict(grants, lineups=[i for i in grants["lineups"] if not isinstance(i, str) or i in known])
        return grants

    def h_users_profile_add(self, key):
        name = self._profile_fields().get("name")
        uid = self._account_of(urllib.parse.unquote(key))["id"]
        return self._profile_answer(uid, self._users_call(self.app.users.add_profile, uid, name))

    def h_users_profile_update(self, key, pid):
        fields = self._profile_fields()
        return self._update_profile(self._account_of(urllib.parse.unquote(key)), pid, fields)

    def h_users_profile_delete(self, key, pid):
        return self._delete_profile(self._account_of(urllib.parse.unquote(key)), pid)

    def h_users_role(self, name):
        name = urllib.parse.unquote(name)
        role = self._body_object().get("role")
        with self.app.home_role_lock:
            stored = self._users_call(self.app.users.set_role, name, role)
            account = self.app.users.get(stored)
            if account["default"]:   # as in h_users_update
                self.app.devices.set_home_role(account["id"], account["role"])
        if not account["default"]:
            self._sign_out(stored)
            if account["role"] != "admin":
                self.app.invites.drop_maker(account["id"])
        return self.h_users_list()

    def _need_full_account(self):
        """A device below its account's role (a TV linked as a viewer) changes nothing of the account, nor does one that
        only switched to it: that takes a sign-in or link by the account, or its PIN. Nor does one on another profile
        than the main one. An admin's changes any account."""
        if not self._full_account():
            self.close_connection = True   # the body is left unread
            raise ApiError(403, "this device cannot do this")

    def _full_account(self):
        return not self.device or bool(self.profile["owner"] and self.role == self.account["role"] and (
            self.is_admin or self.app.users.id_of(self.device["linked_by"]) == self.account["id"]
            or self._pin_lifted(self.device)))

    def _own_account(self, name):
        self._need_full_account()
        name = urllib.parse.unquote(name)
        if not self.is_admin and self.app.users.id_of(name) != self.account["id"]:
            self.close_connection = True   # the body is left unread
            raise ApiError(403, "your account cannot do this")
        return name

    def h_users_pin(self, name):
        self._users_call(self.app.users.set_pin, self._own_account(name), self._body_object().get("pin"))
        return {"pin": True}

    def h_users_pin_clear(self, name):
        self._users_call(self.app.users.clear_pin, self._own_account(name))
        return {"pin": False}

    def h_users_delete(self, name):
        name = urllib.parse.unquote(name)
        cfg = self.app.store.get()
        if len(self.app.users.list()) <= 1 and ((cfg.get("tunnel") or {}).get("mode") or "off") != "off":
            # Deleting the last account would leave the tunnel on with nobody able to sign in remotely.
            raise bad_request("this is the only account and remote access (the tunnel) is on: "
                              "turn the tunnel off first, or add another account")
        uid = self.app.users.id_of(name)   # while there still is one
        deleted = self._users_call(self.app.users.delete, name)
        self._sign_out(uid or deleted)
        self.app.invites.drop_maker(uid or deleted)
        return {"users": self.app.users.list()}

    def h_invites_list(self):
        return {"invites": self.app.invites.list()}

    def h_invites_add(self):
        body = self._body_object()
        self._need_accounts_file()
        if not self._has_admin():
            raise bad_request("Make an admin account first.")
        if self.app.store.get()["mail"]["verify_invites"] and not str(body.get("email") or "").strip():
            raise bad_request("Add their email address: email verification is on.")
        base, home_only = self._invite_base()
        if not base:   # before the invite: its link is shown this once
            raise ApiError(409, "Set the Base URL in coax Settings first")
        wanted = body.get("grants")   # _clean_grants drops changes to a user's grants, which widens a new invite
        if isinstance(wanted, dict) and any(k in wanted for k in ("cut_add", "cut_remove", "add_add", "add_remove")):
            raise bad_request("An invite takes whole lists.")
        grants = self._users_call(self.app.users._clean_grants, self._known_lineups(wanted))
        row, code = self._users_call(self.app.invites.make, self._recorder_user, body.get("name_hint", ""),
                                     body.get("email", ""), body.get("role", "viewer"), grants)
        return {"invite": row, "link": base + "/invite.html?code=" + code, "home_only": home_only,
                "invites": self.app.invites.list()}

    def h_invites_revoke(self, invite_id):
        if not self.app.invites.revoke(invite_id):
            raise not_found("There is no such invite.")
        return self.h_invites_list()

    def h_invites_email(self, invite_id):
        """Mails the invite's link. A new one: the old code is not stored, and it works until the mail has gone."""
        self._body_object()   # read whatever the answer
        row = next((r for r in self.app.invites.list() if r["id"] == invite_id), None)
        if row is None:
            raise not_found("There is no such invite.")
        if not row["email"]:
            raise bad_request("That invite has no email address.")
        mail = lazy("app.mail")
        block = dict(self.app.store.get()["mail"])
        if not mail.ready(block):
            raise bad_request("Set up mail in Settings > Access and send a test first.")
        base = self._invite_base()[0]
        if not base:
            raise ApiError(409, "Set the Base URL in coax Settings first")

        def send(invite, code):
            mail.send(block, invite["email"], "Your coax invite",
                      "Open this link to make your coax account: %s/invite.html?code=%s" % (base, code))
        try:
            self.app.invites.recode(invite_id, send)
        except mail.MailError as exc:
            log.warning("invite mail: %s", exc)
            raise bad_request(str(exc))
        except ValueError as exc:   # used or revoked while the mail went out
            raise not_found(str(exc))
        return self.h_invites_list()

    def _invite_base(self):
        """(address, home_only) of a new invite link: the tunnel's when it is connected, else the Base URL."""
        status = self.app.tunnel.status() if self.app.tunnel is not None else {}
        url = status.get("url") if status.get("state") == "connected" else ""
        base = url or self.app.store.get()["server"].get("base_url") or ""
        return base.strip().rstrip("/"), not url

    def _invite_maker_ok(self, row):
        """Whether whoever made this invite may still invite: the default user, or an admin who is not blocked."""
        maker = self.app.users.get(row["made_by"])
        return bool(maker and (maker["default"] or (maker["role"] == "admin" and not maker["blocked"])))

    def _has_admin(self):
        return any(u["role"] == "admin" and not u["default"] for u in self.app.users.detail())

    def _invite_open(self, row):
        return self._has_admin() and self._invite_maker_ok(row)

    def h_devices_list(self):
        """Every device for an admin, else the caller's. ?user= asks for one user's, with each profile's name."""
        if "user" not in self.query:
            return self._my_devices()
        key = self.query["user"]
        if not self.is_admin and self.app.users.id_of(key) != self.account["id"]:   # also for no such user
            raise ApiError(403, "your account cannot do this")
        account = self._account_of(key)
        names = {p["id"]: p["name"] for p in account["profiles"]}
        main = next(p["name"] for p in account["profiles"] if p["owner"])
        return {"devices": [dict(d, profile=names.get(d["profile"], main))
                            for d in self._devices(account["id"])["devices"]]}

    def _my_devices(self):
        return self._devices(None if self.is_admin else self.account["id"])

    def _devices(self, uid):
        names = {u["id"]: u["name"] for u in self.app.users.detail()}
        return {"devices": [dict(d, user=names.get(d["user"], d["user"])) for d in self.app.devices.list(uid)]}

    def _own_device(self, device_id):
        """The device when the caller may change it: its own, or any for an admin."""
        self._need_full_account()
        device = next((d for d in self._my_devices()["devices"] if d["id"] == device_id), None)
        if not device:
            raise not_found("no such device")
        return device

    def h_devices_rename(self, device_id):
        self._own_device(device_id)
        try:
            self.app.devices.rename(device_id, self._body_object().get("name"))
        except ValueError as exc:
            raise bad_request(str(exc))
        return self._my_devices()

    def h_devices_revoke(self, device_id):
        device = self._own_device(device_id)
        if self.app.devices.revoke(device_id):
            self._audit("device_revoked", name=device["name"], kind=device["kind"])
        return self._my_devices()

    # -- the client API (app/clientapi.py)
    def h_client_server(self):
        return clientapi.server_info(self.app.identity["id"], self.app.store.get(), not self.app.users.none_made(),
                                     self.app.tunnel)

    def h_client_login(self):
        body = self._login_body()
        kind = body.get("kind")
        try:   # before the password: a bad device never tells whether it was right
            device_name = self.app.devices.check(body.get("device_name"), kind)
        except ValueError as exc:
            raise bad_request(str(exc))

        def create(name):
            role = self.app.users.role(name)
            if not authmod.role_at_least(role, "viewer"):
                raise ApiError(403, "your account cannot do this")
            # Its cap is its account's role now, so only a PIN takes it above who signed it in.
            uid = self.app.users.id_of(name)
            return (role,) + self.app.devices.create(uid, device_name, kind, role,
                                                     profile=self.app.users.profile(uid, None)["id"])
        name, (role, device_id, token) = self._login(body, create, via_client=True)
        self._audit("device_added", name=device_name, kind=kind)
        return {"token": token, "device_id": device_id, "user": name, "role": role}

    def h_client_logout(self):
        if not self.device:
            raise bad_request("this request has no device token")
        self.app.devices.revoke(self.device["id"])
        self._audit("logout", name=self.device["name"], via_client=True)
        return {}

    def h_client_me(self):
        device = self.device and {k: self.device[k] for k in ("id", "name", "kind")}
        body = {"user": self.user, "role": self.role, "device": device, "home": self.via == "local"}
        if self.profile:
            body.update(user_id=self.account["id"], profile=self.profile["name"], profile_id=self.profile["id"])
        # Its presence tells an app it may show the profile. Not for the default user: no password to change.
        if not self.trusted and not self.account["default"] and self._full_account():
            body["email"] = self.app.users.email(self.account["id"])
        return body

    def _need_profile(self):
        """A signed-in account that may change itself. 403, not 401: an app takes 401 as signed out."""
        if self.trusted or self.account["default"]:   # at home without a sign-in, or on a home device: no account to change
            self.close_connection = True   # the body is left unread
            raise ApiError(403, "sign in to change your account")
        self._need_full_account()

    def h_client_me_update(self):
        self._need_profile()
        email = self._body_object(limit=64 * 1024).get("email")
        return {"email": self._users_call(self.app.users.set_email, self.account["id"], email)}

    def h_client_me_password(self):
        self._need_profile()
        body = self._body_object(limit=64 * 1024)
        ip = self.client_address[0]
        if not self.app.fails.attempt(ip):   # a stolen token must not be a way to guess the password
            raise ApiError(429, "Too many failed sign-ins. Try again in 15 minutes.")
        def sign_out_others():
            self._sign_out(self.account["id"], session=None if self.device else self._cookie(authmod.COOKIE),
                           device=self.device and self.device["id"])
        try:
            name = self.app.users.change_password(self.account["id"], body.get("current"), body.get("password"),
                                                  sign_out_others)
        except ValueError as exc:   # the new one is refused before the current one is looked at
            self.app.fails.refund(ip)
            raise bad_request(str(exc))
        except Exception:   # a failed write, with the right password
            self.app.fails.refund(ip)
            raise
        if not name:
            raise ApiError(403, "The current password is wrong.")
        self.app.fails.refund(ip)
        return {}

    def h_client_app_password(self):
        self._as_cookie_account()
        self._need_profile()
        return {"password": self._users_call(self.app.users.new_app_password, self.account["id"])}

    def h_client_app_password_revoke(self):
        self._as_cookie_account()
        self._need_profile()
        self._users_call(self.app.users.revoke_app_password, self.account["id"])
        return {}

    def h_welcome(self):
        """What the welcome page shows the browser's account."""
        self._as_cookie_account()
        if not self.account:
            raise ApiError(401, "Sign in first.")
        tv = os.path.join(self.app.store.data_dir, "tv")
        return {"name": self.account["name"], "xtream_user": self.account["name"],
                "web_player": not os.path.islink(tv) and os.path.isfile(os.path.join(tv, "index.html"))}

    def _need_device_or_home(self):
        """The profiles are for a device, and at home for a device about to get its token. Not for a browser."""
        if not self.device and not self.trusted:
            self.close_connection = True   # the body is left unread
            raise ApiError(401, "sign in first")

    def _caller(self):
        """The user whose profiles these are: the device's or browser's, at home without a sign-in the default user."""
        if self.account:
            return self.account
        self._need_accounts_file()
        return self.app.users.default()

    @staticmethod
    def _profile_item(account, profile):
        """A profile as /client/v1 lists it, with the role it gives."""
        return {"id": profile["id"], "name": profile["name"], "role": profile["role"] or account["role"],
                "pin": profile["pin"], "owner": profile["owner"]}

    def _find_profile(self, account, pid, name=None):
        """The user's profile with this id, else (no id given) with this name, else 404."""
        if pid is None:
            name = name.strip().casefold() if isinstance(name, str) else None
            found = next((p for p in account["profiles"] if p["name"].casefold() == name), None)
        else:
            found = next((p for p in account["profiles"] if p["id"] == pid), None)
        if not found:
            raise not_found("no such profile")
        return found

    def _me(self):
        """(user id, profile id) for what belongs to a profile."""
        account, profile = self._me_records()
        return account["id"], profile["id"] or account["id"]

    def _me_records(self):
        """The account and profile behind _me. At home without a sign-in: the main profile of the
        browser's account if it has a session, else of the default user. role and account stay as they are."""
        account, profile = self.account, self.profile
        if self.trusted:
            account = self._cookie_account()
            if not account:
                try:
                    account = self.app.users.default()
                except ValueError as exc:   # users.json cannot be read
                    raise ApiError(503, str(exc))
            profile = next(p for p in account["profiles"] if p["owner"])
        return account, profile

    def h_client_favorites(self):
        return {"favorites": [int(i) for i in self._users_call(self.app.users.favorites, *self._me())]}

    def h_client_favorites_change(self):
        body = self._body_object(limit=256 * 1024)   # room for MAX_IDS in both lists
        add, remove = body.get("add", []), body.get("remove", [])
        if not all(isinstance(v, list) and all(type(i) is int for i in v) for v in (add, remove)):
            raise bad_request("add and remove are lists of channel uids")
        # Only config channels: their ids are never used again, a game channel's number is.
        channels = {str(c.get("id")) for c in self.app.store.get().get("channels") or []}
        allowed = self._allowed()
        if allowed is not None:   # one not shared with the caller is skipped like one that does not exist
            channels &= allowed
        new = self._users_call(self.app.users.change_favorites, *self._me(),
                               [str(i) for i in add if str(i) in channels], [str(i) for i in remove])
        return {"favorites": [int(i) for i in new]}

    def h_client_profiles(self):
        self._need_device_or_home()
        account = self._caller()
        return [self._profile_item(account, p) for p in account["profiles"]]

    def _check_pin(self, account, pin, profile):
        """403 unless pin is the PIN of this profile (an id). A wrong one counts for the address, and from a device also
        for the account that signed it in and for the profile: a new device, another address or account gives no new
        tries, and neither does a right PIN in between."""
        if pin is None:
            raise ApiError(403, "This profile needs its PIN.")
        fails, held = self.app.pin_fails, []
        keys = [self.client_address[0]]
        if self.device:   # a record from before ids has no profile id: its user's id stands for it
            keys += ["account " + self.device["linked_by"].casefold(), "profile %s" % (profile or account["id"])]
        for key in keys:
            if not fails.reserve(key):
                for other in held:
                    fails.refund(other)
                raise ApiError(429, "Too many wrong PINs. Try again in 15 minutes.")
            held.append(key)
        if not self.app.users.check_pin(account["id"], pin, profile):
            self._audit("login_failed", name=account["name"], pin=True, via_client=True)
            raise ApiError(403, "Wrong PIN.")
        for key in held:
            fails.refund(key)

    def _home_cap(self):
        """The cap of a device made at home without a sign-in: the default user's role."""
        return self.app.users.default()["role"]

    def h_client_profiles_select(self):
        """Switch this device to another profile of its user, or at home give a device without a token its first one, on
        the default user. Refusals are 403: a 401 would tell the app that its token is gone."""
        self._need_device_or_home()
        body = self._body_object(limit=64 * 1024)
        users, devices, device = self.app.users, self.app.devices, self.device
        account = self._caller()
        opened = self._find_profile(account, body.get("id"), body.get("name"))
        uid, gives = account["id"], opened["role"] or account["role"]
        if not authmod.role_at_least(gives, "viewer"):
            raise ApiError(403, "your account cannot do this")
        if not device:
            kind = body.get("kind", "home")
            try:
                device_name = devices.check(body.get("device_name") or "Home device", kind)
            except ValueError as exc:
                raise bad_request(str(exc))
        pin = users.pin_mark(uid, opened["id"])   # before the check: a PIN changed meanwhile lifts nothing
        if pin:
            self._check_pin(account, body.get("pin"), opened["id"])
        elif device and not authmod.role_at_least(device["cap"], gives) \
                and uid != users.id_of(device["linked_by"]):   # a stored device that another's sign-in switched here
            raise ApiError(403, "This device cannot switch to that profile.")
        out = {}
        if device:
            devices.set_profile(device["id"], opened["id"], pin)
            device_id, cap = device["id"], device["cap"]
        else:
            with self.app.home_role_lock:
                cap = self._home_cap()
                device_id, out["token"] = devices.create(uid, device_name, kind, cap, pin=pin, profile=opened["id"], home=True)
            self._audit("device_added", name=device_name, kind=kind, profile=opened["name"])
        current = users.get(uid)
        # Deleted or another role meanwhile, which ended its devices before this one was here.
        if not current or users.role(uid) != account["role"]:
            devices.revoke(device_id)
            raise ApiError(403, "This account was just changed. Sign in again.")
        if current["blocked"]:   # the device stays: a block can be lifted
            raise ApiError(403, "This account is blocked.")
        opened_by = {"user": uid, "cap": cap, "pin": pin, "profile": opened["id"]}
        return dict(out, device_id=device_id, user=account["name"], role=self._device_role(account, opened, opened_by),
                    profile=opened["name"], profile_id=opened["id"])

    def _need_owner_profile(self):
        """Profiles are changed from the main profile, by a request that may change the account."""
        if not (self.profile and self.profile["owner"] and self._full_account()):
            self.close_connection = True   # the body is left unread
            raise ApiError(403, "Only this account's main profile can change profiles.")

    def _profile_fields(self):
        body = self._body_object(limit=64 * 1024)
        return {k: body[k] for k in ("name", "pin", "role", "cut", "cut_add", "cut_remove") if k in body}

    def _profile_answer(self, uid, pid):
        account = self.app.users.get(uid)
        return self._profile_item(account, self._find_profile(account, pid))

    def _update_profile(self, account, pid, fields):
        self._find_profile(account, pid)
        self._users_call(lambda: self.app.users.set_profile(account["id"], pid, **fields))
        return self._profile_answer(account["id"], pid)

    def _delete_profile(self, account, pid):
        self._find_profile(account, pid)
        uid = account["id"]
        self._users_call(self.app.users.delete_profile, uid, pid)
        for device in self.app.devices.list(uid):
            if device["profile"] == pid:   # the main profile could give them more than they had
                self.app.devices.revoke(device["id"])
                self._audit("device_revoked", name=device["name"], kind=device["kind"])
        return {}

    def h_client_profile_add(self):
        self._need_owner_profile()
        name = self._profile_fields().get("name")
        uid = self.account["id"]
        return self._profile_answer(uid, self._users_call(self.app.users.add_profile, uid, name))

    def h_client_profile_update(self, pid):
        self._need_owner_profile()
        fields = self._profile_fields()   # before the 404: the body is read whatever the answer
        return self._update_profile(self.account, pid, fields)

    def h_client_profile_delete(self, pid):
        self._need_owner_profile()
        return self._delete_profile(self.account, pid)

    def h_client_link_start(self):
        if not self.app.link_starts.attempt(self.client_address[0]):   # before the body, like _login_body
            raise ApiError(429, "Too many codes. Try again in 15 minutes.")
        body = self._body_object(limit=4096)
        self._need_accounts()
        kind = body.get("kind")
        try:
            name = self.app.devices.check(body.get("device_name"), kind)
        except ValueError as exc:
            raise bad_request(str(exc))
        link = self.app.links.start(name, kind, self.client_address[0])
        if not link:
            raise ApiError(429, "Too many devices are waiting to be linked. Try again in 10 minutes.")
        self._audit("link_started", name=name, kind=kind)
        return link

    def h_client_link_poll(self):
        def create(user, name, kind, cap, linked_by, pin, top, profile):
            account = self.app.users.get(user)
            if not account or account["blocked"] or self._profile_gone(account, profile) \
                    or not authmod.role_at_least(self.app.users.role(user), "viewer"):
                return "expired"
            opened = self.app.users.profile(user, profile)
            if not opened or profile is not None and opened["id"] != profile:
                return "expired"   # deleted since the check: never the main one in its place
            device_id, token = self.app.devices.create(user, name, kind, cap, linked_by, pin, top, profile=opened["id"])
            self.user = account["name"]
            self._audit("device_added", name=name, kind=kind)
            made = {"user": user, "cap": cap, "pin": pin, "top": top, "profile": opened["id"]}
            return {"token": token, "device_id": device_id, "user": account["name"],
                    "role": self._device_role(account, opened, made)}
        answer = self.app.links.poll(self._body_object(limit=4096).get("device_code"), create)
        return {"status": answer} if isinstance(answer, str) else answer

    def h_client_lineups(self):
        cfg = self.app.store.get()
        rows, shared = lazy("app.pvr").lineups(cfg), self._shared(cfg)
        return rows if shared is None else [row for row in rows if row["id"] in shared[1]]

    def _client_lineup(self, cfg, lineup_id):
        """(the lineup, what keeps a row by its channel uid). One that is not shared is as unknown as a missing one."""
        lineup = find_lineup(cfg, lineup_id)
        shared = self._shared(cfg)
        if shared is None:
            return lineup, lambda uid: True
        channels, listed, games = shared
        if lineup_id not in listed:
            raise not_found("unknown lineup %s" % lineup_id)
        base = lazy("app.pvr").GAME_UID_BASE
        return lineup, lambda uid: lineup_id in games if uid > base else str(uid) in channels

    def _catalog_stream(self, provider_id, stream_id):
        """One catalog stream for app.pvr, from the on-disk catalogs (via CatalogCache): no catalog or a broken one
        reads as no stream, never an error here."""
        try:
            entry = self.app.catalogs.get(provider_id)
        except Exception:  # noqa: BLE001 - the clear stream stands without catalog data
            log.warning("pvr: catalog of %s unreadable", provider_id, exc_info=True)
            return None
        return entry["by_id"].get(str(stream_id)) if entry else None

    def h_client_channels(self, lineup_id):
        cfg = self.app.store.get()
        lineup, keep = self._client_lineup(cfg, lineup_id)   # 404 before the 409 of a missing address
        base = self._xc_base()
        if lineup.get("sort") == "provider":   # the same _pnum injection lineup_m3u applies
            cfg = self.app.with_provider_numbers(cfg)
        hub = self.app.hub
        # Asked per channel only when some lineup can say yes.
        served = hub.channel_hls_direct if hub and any(lu.get("direct_hls") for lu in cfg["lineups"]) else None
        limited = self.app.limit_of(*self._viewer())
        if limited:
            served = None      # only MPEG-TS can be held to a limit: an app that knows nothing of limits gets it too
        rows = lazy("app.pvr").channels(cfg, lineup_id, base, catalog_lookup=self._catalog_stream,
                                        output=lazy("app.guide.output"), hls_served=served,
                                        warp=self._warp() is not None, warp_first=self._abroad(), cut=not limited)
        rows = self._named([row for row in rows if keep(row["uid"])])
        for row in rows:    # after the names: an address with a login in it is hidden as itself, not inside coax's
            row["logo"] = lazy("app.logos").link(base, row["logo"], rewind=any(
                (way.get("drm") or {}).get("rewind") for way in row["streams"]))
        return rows

    def h_client_epg(self, lineup_id):
        cfg = self.app.store.get()
        lineup, keep = self._client_lineup(cfg, lineup_id)   # 404 for unknown lineup
        now = int(time.time())
        start = parse_int(self.query.get("start"), "start", default=now - 3 * 3600)
        end = parse_int(self.query.get("end"), "end", default=start + 3 * 86400)
        if end <= start:
            raise bad_request("end must be after start")
        if end - start > 14 * 86400:
            raise bad_request("the EPG window can be at most 14 days")
        only_uid = None
        if "channel" in self.query:   # present-but-empty is a 400 (parse_int), not omitted
            only_uid = parse_int(self.query.get("channel"), "channel")
        try:
            programmes = self.app.browser.programmes(lineup_id, start, end)
        except KeyError:
            raise not_found("unknown lineup %s" % lineup_id)
        if lineup.get("sort") == "provider":   # the same _pnum injection lineup_m3u applies
            cfg = self.app.with_provider_numbers(cfg)
        rows = lazy("app.pvr").epg(cfg, lineup_id, programmes or {}, only_uid=only_uid,
                                   output=lazy("app.guide.output"), start=start, end=end)
        return [row for row in rows if keep(row["channel_uid"])]

    def h_client_media_token(self, uid):
        """A t= for the channel's own addresses, HLS or MPEG-TS. No line is tuned."""
        if not self.device:
            raise bad_request("this request has no device token")
        found = lazy("app.pvr").listed_channel(self.app.store.get(), int(uid), lazy("app.guide.output"))
        if found is None:
            raise not_found("unknown channel %s" % uid)
        self._need_channel(uid)
        return {"t": clientapi.mint(self.app.identity["key"], self.device["id"], str(found[0]["uuid"])),
                "expires_in": clientapi.MEDIA_FOR}

    def h_client_capabilities(self):
        return clientapi.capabilities(self.app.store.get(), self.app.catalogs, self._place,
                                      self.app.recorders.store.usable())

    def _caption_batch(self):
        """(the body, the channel's uid, its id in the config, the batch) of what the caller's app sends of its captions."""
        body = self._body_object(limit=256 * 1024)
        try:
            batch = captionlog.read(body)
        except ValueError as exc:
            raise bad_request(str(exc))
        uid = body.get("id")
        if type(uid) not in (int, str) or not re.fullmatch("[0-9]{1,10}", str(uid)):
            raise bad_request("id must be the channel's uid")
        uid = str(int(uid))
        found = lazy("app.pvr").listed_channel(self.app.store.get(), int(uid), lazy("app.guide.output"))
        if found is None:
            raise not_found("unknown channel %s" % uid)
        self._need_channel(uid)
        return body, uid, str(found[0]["id"]), batch   # a game channel's uid is another game's later

    def h_client_captions(self):
        """The captions of the channel the caller's app plays, kept to build the search for ads on."""
        if not self.app.store.get()["access"]["collect_captions"]:
            raise not_found("this server takes no captions")
        _body, _uid, channel, batch = self._caption_batch()
        captionlog.keep(self.app.store.data_dir, channel, batch)
        self._send_no_content()

    def h_client_ads(self):
        """Where the ads are in what the caller's app plays. Its captions are kept only where an admin wants them."""
        body, uid, channel, batch = self._caption_batch()
        try:
            date = None if body.get("date") is None else captionlog.seconds(body["date"], adbreaks.LATEST)
            if type(body.get("pts", False)) is not bool:
                raise ValueError("pts must be true or false")
        except ValueError as exc:
            raise bad_request(str(exc))
        if self.app.store.get()["access"]["collect_captions"]:
            captionlog.keep(self.app.store.data_dir, channel, batch)
        if batch["stream"] in ("ts", "hls"):
            hub = self.app.hub
            return {"ads": hub.clear_ads(channel, batch["stream"], batch["at"], date, self.device and self.device["id"],
                                         body.get("pts", False)) if hub else []}
        viewer = self.app.drm.viewer(self.user, self.device, self.client_address[0])
        return {"ads": self.app.ads.during(viewer, int(uid), batch, date)}

    def h_client_playing(self):
        """What the caller's app plays, how far it is and how well: every playing.EVERY seconds, and at each change."""
        body = self._body_object(limit=8192)
        try:
            report = playing.read(body, self._log_text)
        except ValueError as exc:
            raise bad_request(str(exc))
        what = body.get("id")
        if type(what) not in (int, str) or not re.fullmatch("[0-9]{1,10}|[0-9a-f]{32}", str(what)):
            raise bad_request("id must be the channel's uid or the recording's id")
        what, ended = str(what), report["state"] == "ended"
        target = (report["kind"], what)
        if report["kind"] == "recording":
            try:
                name = (self._any_recording(what).get("channel") or {}).get("name") or ""   # every user plays them
            except ApiError:
                if not ended:
                    raise
                name = ""   # deleted or out of reach while it played: its play still ends
        else:
            if not re.fullmatch("[0-9]{1,10}", what):
                raise bad_request("id must be the channel's uid")
            what = str(int(what))
            found = lazy("app.pvr").listed_channel(self.app.store.get(), int(what), lazy("app.guide.output"))
            if found is None and not ended:   # a game channel can go while it plays, and its play still ends
                raise not_found("unknown channel %s" % what)
            if found:
                self._need_channel(what)
                target = ("channel", str(found[0]["id"]))   # as the hub knows it: a game channel's uid is another number
            name = found[1] if found else ""
        me = (self.user, self.device, self.client_address[0])
        failed = self.app.playing.note(*me, target, name, report)
        if failed is not None and report["kind"] == "channel" and report["stream"] in ("fairplay", "widevine"):
            self.app.drm.reported(*me, int(what), report["play"], ended)
        if failed:
            log.warning("[%s] the player gave up for %s: %s", self._log_name(name), self._log_viewer(),
                        ", ".join(report["quality"].get("ec") or ["no reason given"]))
        self._send_no_content()
        if report["kind"] == "channel" and not ended and self.app.playing.needs_program(*me, report["play"]):
            self.app.playing.set_program(*me, report["play"], target, self._program_now(int(what)))

    def _program_now(self, uid):
        """{"title", "start", "end"} of what the guide has on a channel now, else None."""
        pvr, output, cfg, now = lazy("app.pvr"), lazy("app.guide.output"), self.app.store.get(), int(time.time())
        try:
            for lineup in cfg.get("lineups") or []:
                if not any(pvr.channel_uid(ch, output) == uid for ch, _number, _name in output.numbered(cfg, lineup["id"])):
                    continue
                rows = pvr.epg(cfg, lineup["id"], self.app.browser.programmes(lineup["id"], now, now + 1) or {},
                               only_uid=uid, output=output, start=now, end=now + 1)
                row = next((r for r in rows if r["start"] <= now < r["end"]), None)
                if row:
                    return {key: row[key] for key in ("title", "start", "end")}
        except Exception:  # noqa: BLE001 - the answer is sent already; Status only lacks the program
            log.warning("the program on channel %s was not read", uid, exc_info=True)
        return None

    def _drm_source(self, uid, system, step, starts=False, repeats=False):
        """(channel name, provider, FastChannels entry, addresses) of a channel some lineup lists, or 404. A play stays
        with the stream it started with, whatever the first one is by now: another one has other keys. It starts on the
        first whose source is not full, of those that go with the key fields the channel list gave the app; else 409."""
        self._drm_asked = time.monotonic()
        pvr, cfg = lazy("app.pvr"), self.app.store.get()
        found = pvr.listed_channel(cfg, int(uid), lazy("app.guide.output"))
        if found is None:
            raise not_found("unknown channel %s" % uid)
        self._need_channel(uid)
        sources = [row for row in pvr.drm_sources(cfg, found[0]) if row[2] == system]
        play = (self.user, self.device["id"] if self.device else self.client_address[0], int(uid), system)
        if starts and sources:
            def fields(row):
                # Not req_data: a FairPlay player sends its raw key request to coax's own address (54 of 54 channels on
                # several services differ in it, and in nothing else).
                return [pvr.relay_drm(*row[3:])[system][1].get(key) for key in pvr._RELAY_KEYS
                        if not (system == "fairplay" and key == "req_data")]
            me = self.app.drm.viewer(self.user, self.device, self.client_address[0])

            def take(row):
                self._drm_stream = row[1]
                return self._claim(row, lambda: self._drm_play(uid, found[1], system), me) and [row]
            sources = self._first_free([row for row in sources if fields(row) == fields(sources[0])], take, found[1], me)
            if not sources:
                self._drm_failed(found[1], system, step, recorder.SOURCE_FULL)
                raise ApiError(409, recorder.SOURCE_FULL)
        source = self.app.drm.source(play, [row[1] for row in sources], starts)
        if source is None:
            self._drm_failed(found[1], system, step, "the channel has no such stream, or no longer the one this play started with", repeats)
            raise not_found("this channel is not available with %s" % system)
        self._drm_stream = source   # what _drm_play counts
        provider, entry = next(row[3:] for row in sources if row[1] == source)
        return found[1], provider, entry, drmrelay.addresses(provider, entry, system)

    def _drm_addresses(self, name, provider, entry, system, step):
        addresses = entry and drmrelay.addresses(provider, entry, system)
        if not addresses:
            self._drm_failed(name, system, step, "FastChannels has no address for it")
            raise not_found("this channel is not available with %s" % system)
        return addresses

    def _drm_play(self, uid, channel, system, asked=0):
        self._drm_noted = self.app.drm.note(self.user, self.device, self.client_address[0], int(uid), channel, system,
                                            self._drm_stream, asked)

    @contextlib.contextmanager
    def _drm_starting(self):
        """The play has its place on the source since _drm_source, and gives it back when it does not start."""
        try:
            yield
        except BaseException:
            self._drm_ended(self._drm_noted)
            raise

    def _drm_ended(self, play=None):
        self.app.drm.ended(self.user, self.device, self.client_address[0], play)

    def _claim(self, row, take, but=None):
        """Hub.claim for a row of pvr.drm_sources."""
        if self.app.hub is None:
            take()
            return True
        return self.app.hub.claim(row[3], row[1][1], take, but)

    def _first_free(self, rows, take, name, but=None, gone=()):
        """What take(row) gives for the first of the rows it gets a place for, or None. A stream nobody watches any more, then
        a browser watch, gives its place up before all are refused, but not for a stream (its place in the channel) that
        take() put in gone."""
        got = next(filter(None, map(take, rows)), None)
        if got is None and self.app.hub is not None:
            got = next(filter(None, (self.app.hub.make_room(row[3], row[1][1], name, but) and take(row) for row in rows
                                     if row[0] not in gone)), None)
        return got

    def _log_text(self, text):
        """A channel's, a device's or a player's own name on one line, without a URL or a login."""
        text = "".join(c for c in " ".join(text.split()) if c.isprintable())
        cfg, hub = self.app.store.get(), lazy("app.hub")
        hub._learn_secrets(cfg)
        return hub._redact(lazy("app.guide").Logins(cfg).text(text))

    def _log_name(self, name):
        """A channel without a name in its M3U is named by its address, so nothing of that is left."""
        return self._log_text(name) or "unnamed channel"

    def _log_viewer(self):
        """The viewer's address and app: the name and kind its device signed in with, else what the player calls itself."""
        name = self.device["name"] if self.device else self.headers.get("User-Agent") or ""
        app = self._log_text(name)[:100]   # cut last, so no cut leaves half a login
        if self.device:   # a report finds the name by the kind after it
            app = ", ".join(filter(None, (app, self.device["kind"])))
        return self.client_address[0] + (" (%s)" % app if app else "")

    def _drm_failed(self, name, system, step, why, repeats=False):
        """repeats: a player asks for it every few seconds, so the same failure is logged once a minute."""
        line = "[%s] %s %s failed for %s: %s" % (self._log_name(name), system, step, self._log_viewer(), why)
        if not repeats or self.app.drm.is_news(line):
            log.warning("%s", line)

    @contextlib.contextmanager
    def _drm_step(self, name, system, step, repeats=False):
        """One line in the log for each step of a protected play, never a source's address, a key or an upstream's answer.
        A failure answers 424, not 502: Cloudflare puts its own page over a 502, and the app never sees why."""
        try:
            yield
        except drmrelay.RelayError as exc:
            self._drm_failed(name, system, step, exc, repeats)
            raise ApiError(424, str(exc))
        if not repeats:
            log.info("[%s] %s %s ready for %s", self._log_name(name), system, step, self._log_viewer())

    def h_client_drm_manifest(self, uid, system, own=False):
        """A redirect to the manifest (with as=json its address in a 200). One FastChannels serves itself is answered
        at coax's own .mpd address: a player asks for that without the device's token, so the address carries a t=."""
        if not own and self.query.get("as", "json") != "json":
            raise bad_request("as can only be json")
        step = "manifest update" if own else "manifest"
        channel, provider, entry, found = self._drm_source(uid, system, step, starts=not own, repeats=own)
        with contextlib.nullcontext() if own else self._drm_starting():
            with self._drm_step(channel, system, step, repeats=own):
                url = self.app.drm.manifest(provider, found)
            kept = []
            early = system == "fairplay" and isinstance(url, str) and drmrelay.starts_early(provider, url, kept)
        self._drm_play(uid, channel, system, self._drm_asked)
        if not own:
            self._ads_in(uid, provider, url)
        if early or sum(kept) >= drmrelay.KEEPS:   # ESPN keeps 4 hours and starts at live
            try:
                lazy("app.providers.fastchannels").mark_rewind(provider, entry)
            except OSError:   # the play goes on; the next one tries again
                log.warning("could not save that a source can rewind", exc_info=True)
        if early:
            url = self._drm_playlist(uid, system, provider, url, "live")
        if isinstance(url, bytes):
            if own:
                return self._send_bytes(200, url, "application/dash+xml", {"Cache-Control": "no-store"})
            token = self.device and clientapi.mint(self.app.identity["key"], self.device["id"], "drm/" + uid)
            url = "%s/client/v1/drm/%s/%s/manifest.mpd%s" % (self._xc_base(), uid, system, "?t=" + token if token else "")
        if "as" in self.query:   # for a client that cannot read where a redirect leads
            return {"location": url}
        self._send_bytes(302, b"", "text/plain", {"Location": url, "Cache-Control": "no-store"})

    def _ads_in(self, uid, provider, url, proxies=None):
        """h_client_ads looks for the ads in what the player gets now."""
        self.app.ads.sent(self.app.drm.viewer(self.user, self.device, self.client_address[0]), int(uid), provider, url, proxies)

    def h_client_drm_mpd(self, uid, system):
        self.h_client_drm_manifest(uid, system, own=True)

    def _warp(self):
        egress = lazy("app.egress")
        return egress.proxies_of(egress.warp_socks(self.app.store.get().get("egress")))

    def _abroad(self):
        """Whether the viewer is known to be in another country than the WARP endpoint: a source that refuses the place
        is not asked directly first. Never waits: an address not looked up yet, and one at home (Tailscale too), is not."""
        ours = lazy("app.egress").warp_country(self.app.store.get().get("egress"))
        if self.via == "local" or not ours:   # nobody's address is looked up for nothing
            return False
        country = (self.headers.get("CF-IPCountry") or "").strip().upper() if self.server.tunnel else ""
        if country in ("", "XX", "T1"):   # Cloudflare does not say or know, or it is Tor
            country = (viewers.describe(self.client_address[0]).get("location") or {}).get("country")
        return bool(country) and country != ours

    def h_client_drm_warp(self, uid, system):
        """As h_client_drm_manifest, for coax's own address of the playlist or DASH manifest: the video is read through
        WARP."""
        if self.query.get("as", "json") != "json":
            raise bad_request("as can only be json")
        step = "manifest through WARP"
        channel, provider, entry, found = self._drm_source(uid, system, step, starts=True)
        with self._drm_starting():
            if self._warp() is None:
                self._drm_failed(channel, system, step, "no WARP endpoint can be used")
                raise not_found("no WARP endpoint can be used")
            with self._drm_step(channel, system, step):
                url = self.app.drm.manifest(provider, found)
        self._ads_in(uid, provider, url, self._warp())
        dash = isinstance(url, bytes) or lazy("app.pvr").relay_drm(provider, entry)[system][0] == "dash"
        if isinstance(url, bytes):   # FastChannels' own manifest has its address there, which only coax asks
            url = drmrelay.at_fastchannels(provider, found["manifest"])
        url = self._drm_playlist(uid, system, provider, url, "warp", "mpd" if dash else "m3u8")
        if "as" in self.query:
            return {"location": url}
        self._send_bytes(302, b"", "text/plain", {"Location": url, "Cache-Control": "no-store"})

    def _drm_playlist(self, uid, system, provider, url, way, ending="m3u8"):
        """coax's own address of the playlist or DASH manifest at url, of the channel's way "warp" or "live"."""
        token = self.device and clientapi.mint(self.app.identity["key"], self.device["id"], "drm/" + uid)
        # A DASH Location can change on every refresh and belongs to just this play.
        origin = (provider["id"], url, os.urandom(16).hex()) if ending == "mpd" else (provider["id"], url)
        name = self.app.renditions.name("drm/" + uid, url, origin, ending)
        return "%s/client/v1/drm/%s/%s/%s/%s%s" % (self._xc_base(), uid, system, way, name, "?t=" + token if token else "")

    def h_client_drm_warp_file(self, uid, system, way, name, under=None):
        """A playlist, DASH manifest, segment or init file of the channel's encrypted stream, read through WARP. Only an
        address coax itself named for this channel, or with under a file under one (a DASH template's). Under
        /fairplay/live/ only the playlists, read the provider's usual way, and they name the segments at the source
        (drmrelay.starts_early)."""
        live = way == "live"   # from the path's own part: a file under a template or a query can hold the word
        if live and system != "fairplay":
            raise not_found("no such file")
        channel, provider, _entry, addresses = self._drm_source(uid, system, "stream", repeats=True)
        found, proxies = self.app.renditions.url("drm/" + uid, name), None if live else self._warp()
        if found is None or found[1][0] != provider["id"] or (live and not name.endswith(".m3u8")) \
                or (under is None) == name.endswith(".dir"):
            self._drm_failed(channel, system, "stream", "coax no longer knows this address; the play has to start again", True)
            raise not_found("no such file")
        if proxies is None and not live:   # never by another way: the source would see the address change
            self._drm_failed(channel, system, "stream", "no WARP endpoint can be used", True)
            raise not_found("no WARP endpoint can be used")
        (url, origin), is_list, is_mpd = found, name.endswith(".m3u8"), name.endswith(".mpd")
        jar = lambda: self.app.drm.cookies((origin[0], origin[-1]))   # noqa: E731 - one per manifest, never per provider
        asked = self.headers.get("Range") or ""
        asked = asked if not (is_list or is_mpd) and re.fullmatch(r"bytes=\d+-\d*", asked) else None
        try:
            if under is not None:
                query = urllib.parse.urlsplit(self.path).query.split("&")
                # Players can append parameters or encode the name. Keep the source's own t= and raw query bytes.
                def ours(pair):
                    key, _, value = pair.partition("=")
                    return urllib.parse.unquote_plus(key) == "t" and clientapi.media_device(
                        self.app.identity["key"], urllib.parse.unquote_plus(value), "drm/" + uid)
                query = [pair for pair in query if not ours(pair)]
                url = drmrelay.under(url, under, "&".join(query))
            if is_mpd and drmrelay.at_fastchannels(provider, url):
                # FastChannels' own manifest, asked as ever. What it names is at the source, and none of it at home:
                # its files have no source address (""), and its own after that, so each channel keeps its cookies.
                url, origin = self.app.drm.manifest(provider, addresses), (origin[0], "", origin[-1])
            if isinstance(url, bytes):
                code, body, at, part = 200, url, found[0], None
            else:
                code, body, at, part = renditions.read(
                    provider, url, origin[1], drmrelay.MAX_MANIFEST if is_mpd else renditions.MAX_PLAYLIST if is_list
                    else renditions.MAX_SEGMENT, asked, proxies, jar())
            if is_mpd:
                files = {name}
                def own(address, ending, rest=""):
                    # Beside the manifest, as a playlist's: a device can reach coax at another address than the Base URL.
                    at = self.app.renditions.name("drm/" + uid, address, origin, ending)
                    files.add(at)
                    at += rest and "/" + rest
                    # In every address: a file beside another one does not get the query of that one.
                    return at + ("&" if "?" in rest else "?") + "t=" + self.media_token if self.media_token else at
                def clock(address):   # the source's own, through WARP like the rest; never one at home
                    return renditions.read(provider, address, "", 4096, None, proxies, jar(), seconds=2)[1].decode("ascii", "replace")
                body, moved = drmrelay.warp_mpd(provider, body, at, own, self.app.limit_of(*self._viewer()),
                                                lambda address: self.app.drm.ahead(address, clock))
                self.app.renditions.dash_files(origin[2], files)
                if moved and origin[1]:   # the player asks this address again; FastChannels' own is asked there each time
                    self.app.renditions.move("drm/" + uid, name, moved)
                code, part = 200, None
            if is_list and live and b"#EXT-X-DEFINE" in body:   # one only the first version was looked at for
                return self._send_bytes(302, b"", "text/plain", {"Location": at, "Cache-Control": "no-store"})
            if is_list:
                query = "?t=" + self.media_token if self.media_token else ""
                # live: a redirect to the source held a player to nothing either, and an app keeps its own limit
                limit = None if live else self.app.limit_of(*self._viewer())
                text, master = drmrelay.warp_playlist(
                    body.decode("utf-8", "replace"), at,
                    lambda address, ending: address if live and ending != "m3u8" else
                    self.app.renditions.name("drm/" + uid, address, origin, ending) + query, limit)
                if limit and not master and url == origin[1]:
                    raise drmrelay.RelayError("playlist: it names no versions to hold to the quality limit")
                code, part, body = 200, None, text.encode()
        except (renditions.RenditionError, drmrelay.RelayError) as exc:
            self._drm_failed(channel, system, "stream", "not read%s: %s" % ("" if live else " through WARP", exc), True)
            raise ApiError(404 if getattr(exc, "status", 0) == 404 else 424, str(exc))
        headers = {"X-Content-Type-Options": "nosniff", **({"Content-Range": part} if part else {})}
        if is_list or is_mpd:
            self._drm_play(uid, channel, system, self._drm_asked)
            headers["Vary"] = "Accept-Encoding"
            # Some list hours of video, a t= on every line, and a player reads them again every few seconds.
            if re.search(r"(?i)\bgzip\b(?!\s*;\s*q=0(\.0*)?\s*(,|$))", self.headers.get("Accept-Encoding") or ""):
                body, headers["Content-Encoding"] = gzip.compress(body, 6), "gzip"
        ending = (under or name).rpartition(".")[2].lower()
        self._send_raw(code, body, renditions.TYPES.get(ending, renditions.TYPES["bin"]), headers)

    def h_client_drm_certificate(self, uid):
        channel, provider, entry, found = self._drm_source(uid, "fairplay", "certificate")
        self._send_certificate(channel, provider, entry, found)

    def _send_certificate(self, name, provider, entry, found):
        with self._drm_step(name, "fairplay", "certificate"):
            body = self.app.drm.certificate(provider, entry, found)
        self._send_bytes(200, body, "application/octet-stream", {"Cache-Control": "no-store"})

    def _key_request(self):
        try:
            key_request = self._raw_body(drmrelay.MAX_KEY_REQUEST)   # read before any refusal: the connection lives on
            if not key_request:
                raise bad_request("send the player's key request as the body, with its Content-Length")
        except ApiError:
            self.close_connection = True   # the body is left unread
            raise
        return key_request

    def _license(self, name, provider, entry, system, key_request, refused=None):
        """FastChannels' answer to a player's key request. refused is called when the source says no, not when it fails."""
        found = self._drm_addresses(name, provider, entry, system, "license")
        with self._drm_step(name, system, "license"):
            try:
                return self.app.drm.license(provider, found, key_request)
            except drmrelay.RelayError as exc:
                if refused and 400 <= exc.status < 500:
                    refused()
                raise

    def h_client_drm_license(self, uid, system):
        key_request = self._key_request()
        channel, provider, entry, _found = self._drm_source(uid, system, "license")
        body = self._license(channel, provider, entry, system, key_request)
        self._drm_play(uid, channel, system, self._drm_asked)
        self._send_bytes(200, body, "application/octet-stream", {"Cache-Control": "no-store"})

    def _recordings_call(self, what, fn, *args):
        """A 503 when the disk does not do it or the folder is gone, never a 404 or an empty list: the app would forget
        its recordings."""
        root = self.app.recorders.store.root
        if os.path.exists(root) and not os.path.isdir(root):   # the default mount, /dev/null: off, and no news for the log
            raise ApiError(503, "recordings are off on this server")
        try:
            answer = fn(*args)
            if not self.app.recorders.store.usable():   # asked last: the store calls a missing folder an empty one
                raise FileNotFoundError
            return answer
        except (OSError, KeyError, ValueError) as exc:
            log.warning("cannot %s: %s", what, type(exc).__name__)
            raise ApiError(503, "the recordings folder did not answer, try again")

    @property
    def _recorder_user(self):
        """The id of the user whose recordings are this caller's own: the default user's at home without a sign-in."""
        if not self.trusted:
            return self.account["id"]
        try:
            return self.app.users.default()["id"]
        except ValueError as exc:   # users.json cannot be read
            raise ApiError(503, str(exc))

    def _recording(self, rec):
        """One recording as this caller sees it."""
        return self._named(self._recordings_call("read recording " + rec["id"], clientapi.recording, rec,
                                                 self.app.recorders.store, self._recorder_user, self._owner_of(rec)))

    def _owner_of(self, rec):
        """The name of who recorded it, for a manager or above, else None (also once the account is gone)."""
        if not authmod.role_at_least(self.role, "manager"):
            return None
        account = self.app.users.get(rec.get("owner"))
        return account and account["name"]

    def _any_recording(self, rec_id):
        rec = self._recordings_call("read recording " + rec_id, self.app.recorders.store.get, rec_id)
        if rec is None or self._hidden_recording(rec):
            raise not_found("no such recording")
        return rec

    def _cut_from_profile(self, rec):
        """True when the open profile has the recording's channel cut, which hides the user's own recordings
        too. A cut on the user hides other users' recordings of that channel, never their own (_hidden_recording)."""
        cut = (self.profile or {}).get("cut") or []
        return str((rec.get("channel") or {}).get("uid")) in cut

    def _hidden_recording(self, rec):
        """True when this request may not know of the recording: cut from the open profile, or another user's of a
        channel the account may not play (also once the channel is gone from config)."""
        if self._cut_from_profile(rec):
            return True
        if not self._filtered() or rec.get("owner") == self._recorder_user:
            return False
        uid = (rec.get("channel") or {}).get("uid")
        return uid is None or not self._may_play(uid)

    def _own_recording(self, rec_id):
        """The recording when the caller may stop or delete it: their own, or any for an admin."""
        rec = self._any_recording(rec_id)
        if rec.get("owner") != self._recorder_user and not self.is_admin:
            raise ApiError(403, "this is another user's recording")
        return rec

    def h_client_recordings(self):
        found = self._recordings_call("list the recordings", self.app.recorders.store.all)
        return {"recordings": [self._recording(rec) for rec in found if not self._hidden_recording(rec)]}

    def h_client_recordings_start(self):
        body = self._body_object(limit=4096)
        uid, end, now = body.get("channel"), body.get("end"), time.time()
        if type(uid) is not int:   # not isinstance: true is an int
            raise bad_request("channel must be the channel's uid")
        if "end" in body and (type(end) not in (int, float) or not now < end <= now + RECORD_AHEAD):
            raise bad_request("end must be a unix time in the next 12 hours")
        pvr, cfg = lazy("app.pvr"), self.app.store.get()
        found = pvr.listed_channel(cfg, uid, lazy("app.guide.output"))
        if found is None:
            raise not_found("unknown channel %s" % uid)
        self._need_channel(uid)
        channel, name = found
        rows = pvr.drm_sources(cfg, channel)
        if not rows or rows[0][0]:   # the main stream only, or the next the relay plays while its source is full
            raise ApiError(409, recorder.NO_COPY)
        program = self._program_on_now(cfg, uid, now)
        if end is None:
            if program is None:
                raise bad_request("end is needed: the guide has no program on this channel now")
            end = min(program["end"] + cfg["recorder"]["pad"]["post"], now + RECORD_AHEAD)
        mains = list({row[0]: row for row in reversed(rows)}.values())[::-1]   # the first way of each stream
        mains.sort(key=recorder.reach)
        user, profile = self._recorder_user, self._me()[1]   # at home a browser's session: it reads that bell
        asked, why = set(), []

        def start(row):
            """(the recording, whether it is a new one), or None when the next stream is to be tried."""
            if row[0] in asked:
                return None     # its source gave nothing already
            _place, (_provider_id, stream_id), _system, *source = row
            try:
                return self._recordings_call("start a recording", self.app.recorders.start, user,
                                             {"uid": uid, "name": name}, *source, stream_id, end, program,
                                             lambda take: self._claim(row, take), profile)
            except recorder.Refused as exc:
                if str(exc) not in recorder.TRY_NEXT:
                    raise ApiError(409, str(exc))
                why.append(str(exc))
                if str(exc) != recorder.SOURCE_FULL:
                    asked.add(row[0])
                return None
        got = self._first_free(mains, start, name, gone=asked)
        if not got:
            raise ApiError(409, next((text for text in why if text != recorder.NO_COPY), recorder.NO_COPY))
        rec, created = got
        self._send_json(201 if created else 200, self._recording(rec))

    def _program_on_now(self, cfg, uid, now):
        """The EPG row of what is on the channel now, None when the guide has none or cannot be read."""
        now = int(now)
        for lineup in cfg.get("lineups") or []:
            try:
                programmes = self.app.browser.programmes(lineup["id"], now, now + 1)
                for row in lazy("app.pvr").epg(cfg, lineup["id"], programmes or {}, only_uid=uid,
                                               output=lazy("app.guide.output"), start=now, end=now + 1):
                    if row["start"] <= now < row["end"]:
                        return row
            except Exception as exc:  # noqa: BLE001 - a recording does not need the guide, another lineup may have it
                log.warning("cannot read the guide for channel %s: %s", uid, type(exc).__name__)
        return None

    def h_client_recordings_stop(self, rec_id):
        self._raw_body()   # ignored, but left unread it could cost the client the answer
        self._own_recording(rec_id)
        # Retention can remove the finished recording immediately. Return the successful stop
        # even then, with playability determined by what is still on disk.
        stopped = self._recordings_call("stop recording " + rec_id, self.app.recorders.stop, rec_id, "done")
        return self._recording(stopped or self._any_recording(rec_id))

    def h_client_recordings_delete(self, rec_id):
        self._own_recording(rec_id)
        self._recordings_call("stop recording " + rec_id, self.app.recorders.stop, rec_id)
        self._recordings_call("delete recording " + rec_id, self.app.recorders.store.delete, rec_id)
        self.app.recorders.prune()
        self._send_no_content()

    def h_client_recordings_position(self, rec_id):
        position = self._body_object(limit=4096).get("position")
        if type(position) not in (int, float) or not 0 <= position <= sys.float_info.max:   # NaN and Infinity are JSON here
            raise bad_request("position must be a number of seconds, 0 or more")
        self._any_recording(rec_id)
        self._recordings_call("save the position in recording " + rec_id, self.app.recorders.store.set_position, rec_id,
                              self._recorder_user, position)
        self.app.recorders.store.playing(rec_id)
        self._send_no_content()

    def _played_recording(self, rec_id):
        """The recording a playlist or file is asked of. A t= was made for it (_media_device) by a caller who may play it;
        without one the route's role has checked the caller."""
        if self.media_token:
            # The address outlives a ceiling set since it was made (self.role is "viewer" for any media address).
            if not authmod.role_at_least(self.profile["role"] or self.account["role"], "viewer"):
                raise ApiError(403, "your account cannot do this")
        rec = self._any_recording(rec_id)
        self.app.recorders.store.playing(rec_id)
        return rec

    def _needs_system(self, rec, system):
        if not self._recordings_call("read recording " + rec["id"], clientapi.playable, rec, self.app.recorders.store)[system]:
            raise not_found("this recording does not play with %s" % system)

    def _recording_address(self, rec_id, system, token):
        """What gives a name in a playlist its address."""
        query = token and "?t=" + token
        return lambda name: "/client/v1/recordings/%s/%s/%s%s" % (
            rec_id, system if name.endswith(".m3u8") else "files", name, query)

    def _recording_entry(self, rec):
        """(provider, entry) of the recorded stream as FastChannels has it now, (None, None) once it is gone."""
        provider = next((p for p in self.app.store.get()["providers"]
                         if p["id"] == rec["provider"] and p.get("enabled", True) is not False), None)
        entry = provider and lazy("app.providers.fastchannels").load_state(provider["id"])["resolved"].get(str(rec["stream"]))
        return (provider, entry) if entry else (None, None)

    def _recording_token(self, rec):
        """The t= for the addresses in an answer about rec: the one asked with, which must not renew itself, else a new
        one for the caller's device, else "" (at home without a device none is needed)."""
        if self.media_token or not self.device:
            return self.media_token
        return clientapi.mint(self.app.identity["key"], self.device["id"], rec["id"],
                              rec["end"] - rec["start"] + clientapi.MEDIA_FOR, clientapi.RECORDING)

    def _fairplay_content_id(self, rec):
        """The content ID FastChannels names for the recording's FairPlay key, or None."""
        content_id = (self._recording_entry(rec)[1] or {}).get("fairplay_content_id")
        # It goes into a header.
        return content_id if isinstance(content_id, str) and re.fullmatch("[!-~]+", content_id) else None

    def h_client_recordings_play(self, rec_id):
        rec = self._any_recording(rec_id)
        view = self._recording(rec)
        systems = [system for system, playable in view["playable"].items() if playable]   # FairPlay first
        if not systems:
            raise not_found("nothing of this recording can be played yet")
        base = self._xc_base()
        token = self._recording_token(rec)
        streams = []
        for system in systems:
            at = "%s/client/v1/recordings/%s/%s/" % (base, rec_id, system)
            drm = {"type": system, "key_system": lazy("app.pvr").KEY_SYSTEMS[system],
                   "manifest_url": base + self._recording_address(rec_id, system, token)("master.m3u8")}
            if system == "fairplay":
                drm["certificate_url"] = at + "certificate"
            drm["license_url"] = at + "license"
            content_id = system == "fairplay" and self._fairplay_content_id(rec)
            if content_id:
                drm["content_id"] = content_id
            streams.append({"kind": "hls", "drm": drm})
        self._send_json(200, {"streams": streams, "position": view["position"], "duration": view["duration"],
                              "in_progress": view["state"] == "recording"})

    def h_client_recordings_master(self, rec_id, system):
        rec = self._played_recording(rec_id)
        self._drm_ended()   # as in h_stream
        self._needs_system(rec, system)
        headers = {"Cache-Control": "no-store"}
        content_id = system == "fairplay" and self._fairplay_content_id(rec)
        if content_id:
            headers["X-Coax-Fairplay-Content-Id"] = content_id
        # A quality level with nothing saved (never with the keys its copy needs) would be a variant no player can play.
        store = self.app.recorders.store
        saved = {track["id"] for track in rec["tracks"] if track["kind"] == "video" and self._recordings_call(
            "read recording " + rec_id, store.has_rows, rec_id, track["id"])}
        tracks = [track for track in rec["tracks"] if track["kind"] != "video" or track["id"] in saved or not saved]
        body = hls.master(tracks, self._recording_address(rec_id, system, self._recording_token(rec)))
        self._send_bytes(200, body.encode(), "application/vnd.apple.mpegurl", headers)

    def h_client_recordings_track(self, rec_id, system, track_id):
        rec = self._played_recording(rec_id)
        self._needs_system(rec, system)
        track = next((track for track in rec["tracks"] if track["id"] == track_id and track.get("url") != ""), None)
        if track is None:
            raise not_found("no such track")
        # Read after rec: one that is over then has all of its rows here.
        rows = self._recordings_call("read recording " + rec_id, self.app.recorders.store.rows, rec_id, track_id)
        if not rows and not track.get("target") and rec["state"] == "recording":
            # A playlist now would state a target duration that changes once the source's own is read.
            raise ApiError(503, "nothing of this track is saved yet")

        def others():
            return [self._recordings_call("read recording " + rec_id, self.app.recorders.store.rows, rec_id, other["id"])
                    for other in rec["tracks"] if other["id"] != track_id and other.get("url") != ""]
        try:
            body = hls.media(rows, system, rec["state"] != "recording",
                             self._recording_address(rec_id, system, self.media_token),   # the same t= at every reload
                             track.get("target", 0), others)
        except ValueError as exc:
            raise not_found(str(exc))
        if rows and "#EXTINF" not in body:      # only the newest, which is not listed yet: Shaka gives up on an empty playlist
            raise ApiError(503, "nothing of this track can be played yet")
        self._send_bytes(200, body.encode(), "application/vnd.apple.mpegurl", {"Cache-Control": "no-store"})

    def h_client_recordings_file(self, rec_id, name):
        self._played_recording(rec_id)
        path = self._recordings_call("read recording " + rec_id, self.app.recorders.store.path, rec_id, name)
        if path is None:
            raise not_found("no such file")
        self._send_file(path, renditions.TYPES[name.rpartition(".")[2]], ranges=True)

    def _recording_source(self, rec_id, system, step):
        """(its name in the log, provider, entry) that a certificate or key for the recording comes from."""
        name = "recording " + rec_id
        rec = self._any_recording(rec_id)
        self._needs_system(rec, system)
        provider, entry = self._recording_entry(rec)
        if not entry:
            self._drm_failed(name, system, step, "its channel is gone from FastChannels, or the provider is off")
            raise ApiError(410, "this channel is gone from FastChannels or its provider is switched off, so its recordings cannot get a key")
        return name, provider, entry

    def h_client_recordings_certificate(self, rec_id):
        name, provider, entry = self._recording_source(rec_id, "fairplay", "certificate")
        self._send_certificate(name, provider, entry, self._drm_addresses(name, provider, entry, "fairplay", "certificate"))

    def h_client_recordings_license(self, rec_id, system):
        key_request = self._key_request()
        name, provider, entry = self._recording_source(rec_id, system, "license")
        body = self._license(name, provider, entry, system, key_request,
                             lambda: self._note_license(rec_id, refused=True))
        self._note_license(rec_id, refused=False)
        self._send_bytes(200, body, "application/octet-stream", {"Cache-Control": "no-store"})

    def _note_license(self, rec_id, refused):
        """Keeps whether the source still gives keys for the recording. The player's answer never depends on it."""
        store = self.app.recorders.store
        try:
            if refused:
                store.refuse(rec_id, self._recorder_user, time.time())
            elif (store.get(rec_id) or {}).get("refused"):
                store.update(rec_id, refused=[])
        except (OSError, KeyError, ValueError) as exc:
            log.warning("cannot note the license of recording %s: %s", rec_id, type(exc).__name__)

    def h_client_link_approve(self):
        """Link the device that shows user_code to the caller's account and open profile. At home without a sign-in that
        is the default user, whatever the body names (a TV on a named user takes a sign-in as them), and a PIN on its
        main profile has to be sent. "own": the welcome page's, for the account of the browser's session at home too."""
        body = self._body_object(limit=4096)
        if body.get("own") is True and not self.device:
            account = self._cookie_account()   # read once: a sign-out between two reads would leave the default user
            if not account:   # never on to the default user in their place
                raise ApiError(401, "Sign in first.")
            self._set_account(account)
            self.role, self.trusted = account["role"], False
        pin, linked_by, profile = None, None, None
        if self.trusted:
            account = self._caller()
            user, account_name, own, cap = account["id"], account["name"], account["role"], self._home_cap()
        else:
            user, account_name, own, cap = self.account["id"], self.user, self.role, "admin"
            profile = self.profile["id"]
            if self.device:   # the TV ends as its approver does: with whoever linked that
                cap, linked_by = self.device["cap"], self.device["linked_by"]
                pin = self.device["pin"] if self._pin_lifted(self.device) else None
        role = own if body.get("role") is None else body["role"]
        if role not in authmod.ROLES:
            raise bad_request("A role is one of %s." % ", ".join(authmod.ROLES))
        if not authmod.role_at_least(own, role):
            raise ApiError(403, "This device can be at most a %s." % own)
        if self.trusted:
            main = next(p for p in account["profiles"] if p["owner"])
            if main["pin"]:
                self._check_pin(account, body.get("pin"), main["id"])
        fails, address = self.app.fails, self.client_address[0]
        if not fails.reserve(address):
            raise ApiError(429, "Too many failed sign-ins. Try again in 15 minutes.")

        def still():
            if self.device:
                return any(d["id"] == self.device["id"] for d in self.app.devices.list())
            return self.trusted or self.app.users.id_of(self.app.sessions.user_for(self._cookie(authmod.COOKIE))) == user
        cap = authmod.lower_role(role, cap)
        if cap == role:
            pin = None   # else it is above the cap, and only while the PIN holds
        device = self.app.links.approve(body.get("user_code"), user, cap, linked_by, still, pin, pin and role, profile)
        if not device:
            self._audit("link_failed")
            raise ApiError(403, "That code is wrong or has expired.")
        fails.refund(address)   # not clear(): linking a device of one's own must give no new password tries
        self._audit("link_approved", name=device[0], kind=device[1], role=role, account=account_name)
        return {"device_name": device[0], "kind": device[1], "user": account_name, "role": role}

    def h_audit(self):
        try:
            limit = max(1, min(int(self.query.get("limit") or 500), 5000))
        except ValueError:
            raise bad_request("limit must be a number")
        rows = audit.read(self.app.store.data_dir, limit)
        for row in rows:
            if row.get("via") == "local":
                row["host"] = viewers.describe(row.get("ip")).get("host")
        return {"entries": rows}

    def h_tunnel_get(self):
        conf = configmod.mask(self.app.store.get())["tunnel"]
        if self.app.tunnel is not None:
            state = self.app.tunnel.status()
        elif conf.get("mode") != "off":
            state = {"state": "error", "url": "",
                     "error": "The tunnel is not running: coax could not open its tunnel port %d, or cloudflared could not start (see Logs)" % TUNNEL_PORT}
        else:
            state = {"state": "off", "url": "", "error": ""}
        return dict(conf, state=state["state"], url=state.get("url", ""), error=state.get("error", ""),
                    accounts=not self.app.users.empty())

    def h_tunnel_put(self):
        body = self._body_object()
        mode = body.get("mode")
        if mode not in configmod.TUNNEL_MODES:
            raise bad_request("mode must be off, free or account")
        if mode != "off" and self.app.users.empty():
            raise bad_request("Add an account first: with the tunnel on, nobody could sign in from outside without one")
        hostname = self._tunnel_host(body)
        token = body.get("api_token")

        def mutate(cfg):
            self._not_home_name(cfg, hostname)
            t = cfg["tunnel"]
            t["mode"] = mode
            if "hostname" in body and hostname != t.get("hostname"):
                t["hostname"] = hostname
                for key in configmod.TUNNEL_CONNECT:   # Connect's tunnel and record were for the old name
                    t[key] = ""
            if isinstance(token, str) and token != configmod.MASK:
                t["api_token"] = token.strip()
        self.app.store.update(mutate)
        return self.h_tunnel_get()

    @staticmethod
    def _tunnel_host(body, required=False):
        hostname = str(body.get("hostname") or "").strip().lower().rstrip(".")
        if (hostname or required) and not configmod.HOSTNAME_RE.fullmatch(hostname):
            raise bad_request("Hostname must be a name like coax.example.com, without https:// or a path")
        return hostname

    @staticmethod
    def _not_home_name(cfg, hostname):   # within the save: the other name can be saved at the same moment
        if hostname and hostname == cfg["home_https"]["hostname"]:
            raise bad_request("%s is the secure address at home. The tunnel needs a name of its own" % hostname)

    def _tunnel_token(self, body):
        token = str(body.get("api_token") or "").strip()
        if token == configmod.MASK:
            token = self.app.store.get()["tunnel"].get("api_token", "")
        if not token:
            raise bad_request("Paste a Cloudflare API token first")
        return token

    def h_tunnel_test(self):
        """Check a token and hostname (unsaved values; the mask means the saved token). Changes nothing."""
        body = self._body_object()
        hostname = self._tunnel_host(body, required=True)
        return lazy("app.cloudflare").test(self._tunnel_token(body), hostname)

    def h_tunnel_connect(self):
        """Create or reuse the tunnel and DNS record in the user's account, save it all and switch to account mode."""
        body = self._body_object()
        if self.app.users.empty():
            raise bad_request("Add an account first: with the tunnel on, nobody could sign in from outside without one")
        hostname = self._tunnel_host(body, required=True)
        self._not_home_name(self.app.store.get(), hostname)   # before anything changes at Cloudflare
        token = self._tunnel_token(body)
        cf = lazy("app.cloudflare")
        saved = self.app.store.get()["tunnel"]
        try:
            result = cf.connect(token, hostname, saved if saved.get("hostname") == hostname else {})
        except cf.CloudflareError as exc:
            raise bad_request(str(exc))

        def mutate(cfg):
            self._not_home_name(cfg, hostname)
            cfg["tunnel"].update(mode="account", api_token=token, hostname=hostname,
                                 **{k: result[k] for k in configmod.TUNNEL_CONNECT})
        self.app.store.update(mutate)
        return dict(self.h_tunnel_get(), dns=result["dns"], record=result["record"], message=result["message"])

    def h_home_https_get(self):
        cfg = self.app.store.get()
        outside, home = cfg["tunnel"]["hostname"], cfg["home_https"]["hostname"]
        first, _, rest = outside.partition(".")
        state = self.app.home_https.status() if self.app.home_https is not None else {
            "state": "error" if home else "off", "url": "", "address": "", "until": 0,
            "note": "", "error": "The secure address is not running (see Logs)" if home else ""}
        return dict(state, hostname=home, suggested="%s-home.%s" % (first, rest) if "." in rest else "",
                    port=HTTPS_PORT, token=bool(cfg["tunnel"]["api_token"]))

    def h_home_https_put(self):
        """Switch the secure address on with a name, off with an empty one. The work goes on in app.homehttps."""
        hostname = self._tunnel_host(self._body_object())

        def mutate(cfg):
            if hostname and not cfg["tunnel"]["api_token"]:
                raise bad_request("Connect your Cloudflare account under Tunnel first: coax uses its API token for this")
            if hostname and hostname == cfg["tunnel"]["hostname"]:
                raise bad_request("%s is the tunnel's name. Pick another one, like %s" % (
                    hostname, "coax-home." + (hostname.partition(".")[2] if hostname.count(".") > 1 else hostname)))
            cfg["home_https"]["hostname"] = hostname
        self.app.store.update(mutate)
        if self.app.home_https is not None:
            self.app.home_https.again()   # the same name saved again is a wish to try again
        return self.h_home_https_get()

    def h_healthz(self):
        self._send_bytes(200, b"ok", "text/plain; charset=utf-8", {"Cache-Control": "no-store"})

    def h_output_m3u(self, raw_id):
        # "<lineup>" is the whole/MPEG-TS part; "<lineup>-hls" the HLS part of a split lineup. A lineup
        # id ending in -hls keeps its own playlist unless a split part claims the suffix: the split
        # part exists only when the lineup without the suffix splits (checked in output.lineup_split).
        cfg = self.app.store.get()
        part = None
        lineup_id = raw_id
        try:
            from app.guide import output as _output

            def split(key):
                _output.prepare_tv_numbers(cfg, key)
                return _output.lineup_split(cfg, key)

            if raw_id.endswith("-hls") and split(raw_id[:-4]):
                lineup_id, part = raw_id[:-4], "hls"
            elif split(raw_id):
                part = "ts"   # a split lineup's own address is its MPEG-TS part (the address its DVR source already holds)
        except Exception:  # noqa: BLE001 - a failed check serves the literal lineup below
            pass
        find_lineup(cfg, lineup_id)
        if not (cfg["server"].get("base_url") or "").strip():
            raise ApiError(409, "Set the Base URL in coax Settings first")
        text = self.app.lineup_m3u(cfg, lineup_id, part)
        self._send_bytes(200, text.encode("utf-8"), "audio/x-mpegurl; charset=utf-8", {"Cache-Control": "no-cache"})

    def h_output_xmltv(self, lineup_id):
        cfg = self.app.store.get()
        find_lineup(cfg, lineup_id)
        try:
            path = lazy("app.guide.output").xmltv_path(lineup_id)
        except ValueError:
            path = None   # a legacy id guide.check_id rejects: answer an empty guide, never a 500
        handle = None
        if path:
            try:
                handle = open(path, "rb")   # open first: a refresh swapping the file mid-read serves the old file whole
            except OSError:
                handle = None
        if handle is None:
            body = b'<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax"></tv>\n'
            return self._send_bytes(200, body, "application/xml; charset=utf-8", {"Cache-Control": "no-cache"})
        with handle:
            self._stream_socket()
            self.send_response(200)
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.send_header("Content-Length", str(os.fstat(handle.fileno()).st_size))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            if self.command == "HEAD":
                return
            while True:
                chunk = handle.read(256 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def _shared_tvg_ids(self, cfg, lineup_id):
        """The tvg-ids of the lineup's channels that are this request's, None without a filter; 404 for a lineup
        that is unknown or not shared."""
        _lineup, keep = self._client_lineup(cfg, lineup_id)
        if not self._filtered():
            return None
        output, pvr = lazy("app.guide.output"), lazy("app.pvr")
        return {output.tvg_id(ch) for ch, _number, _name in output.numbered(cfg, lineup_id)
                if keep(pvr.channel_uid(ch, output))}

    def h_livetv_xmltv(self, lineup_id):
        cfg = self.app.store.get()
        keep = self._shared_tvg_ids(cfg, lineup_id)   # 404 for unknown lineup
        _livetv = lazy("app.guide.livetv")
        if self.command == "HEAD":
            # M2: a HEAD must never trigger generation (ensure() generates synchronously on a cold
            # lineup): serve the file already there, or the empty guide below — the h_stream_master
            # treatment in _dispatch.
            try:
                path = _livetv.prog_path(lineup_id)
            except ValueError:
                path = None
        else:
            path = _livetv.ensure(lineup_id, cfg, self.app.browser, get_cfg=self.app.store.get)
        handle = None
        if path:
            try:
                handle = open(path, "rb")   # open first: a background refresh swapping the file serves the old one whole
            except OSError:
                handle = None
        if handle is None:
            body = b'<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax"></tv>\n'
            return self._send_bytes(200, body, "application/xml; charset=utf-8", {"Cache-Control": "no-cache"})
        with handle:
            if keep is not None:
                # Element by element, as xcapi.write_xmltv: a guide can be far bigger than what is kept of it.
                parts = [b'<?xml version="1.0" encoding="UTF-8"?>\n<tv generator-info-name="coax">\n']
                try:
                    for _event, elem in ElementTree.iterparse(handle):
                        if elem.tag not in ("channel", "programme"):
                            continue
                        if elem.get("id" if elem.tag == "channel" else "channel") in keep:
                            elem.tail = "\n"
                            parts.append(ElementTree.tostring(elem, encoding="utf-8", xml_declaration=False))
                        elem.clear()
                except ElementTree.ParseError:
                    log.warning("the guide of lineup %s is damaged: sending what reads", lineup_id)
                body = b"".join(parts) + b"</tv>\n"
                return self._send_bytes(200, body, "application/xml; charset=utf-8", {"Cache-Control": "no-cache"})
            self._stream_socket()
            self.send_response(200)
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.send_header("Content-Length", str(os.fstat(handle.fileno()).st_size))
            self.send_header("Cache-Control", "no-cache")
            self.end_headers()
            if self.command == "HEAD":
                return
            while True:
                chunk = handle.read(256 * 1024)
                if not chunk:
                    break
                self.wfile.write(chunk)

    def h_livetv_m3u(self, lineup_id):
        cfg = self.app.store.get()
        keep = self._shared_tvg_ids(cfg, lineup_id)   # 404 for unknown lineup
        if not (cfg["server"].get("base_url") or "").strip():
            raise ApiError(409, "Set the Base URL in coax Settings first")
        if self.command != "HEAD":   # M2: a HEAD must not trigger generation (see h_livetv_xmltv)
            lazy("app.guide.livetv").ensure(lineup_id, cfg, self.app.browser, get_cfg=self.app.store.get)
        text = self.app.lineup_m3u(cfg, lineup_id, livetv=True)
        if keep is not None:
            head, *entries = text.split("#EXTINF")
            found = ((re.search(' tvg-id="([^"]*)"', entry), entry) for entry in entries)
            text = head + "".join("#EXTINF" + entry for tvg, entry in found if tvg and tvg.group(1) in keep)
        self._send_bytes(200, text.encode("utf-8"), "audio/x-mpegurl; charset=utf-8", {"Cache-Control": "no-cache"})

    def _stream_socket(self):
        """Time out a stalled write and notice a peer that vanished without closing (TCP keepalive)."""
        try:
            self.connection.settimeout(STREAM_CHUNK_TIMEOUT)
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            for opt, val in (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3)):
                if hasattr(socket, opt):
                    self.connection.setsockopt(socket.IPPROTO_TCP, getattr(socket, opt), val)
        except OSError:
            pass

    @property
    def _place(self):
        return "home" if self.via == "local" else "away"

    def _viewer(self):
        """(the place whose quality limit of Settings this request has, what its address asks for): App.limit_of. At home
        only a device of coax's apps has one: Channels DVR and other machines there are never limited, None. Away,
        everyone is."""
        return (self._place if self._place == "away" or self.device else None,
                tuple(parse_int(self.query[key], key, low=low, high=high) if key in self.query else 0
                      for key, (low, high) in configmod.QUALITY_LIMITS.items()))

    def h_stream(self, uuid, on_tuned=None):
        hub = self.app.hub
        if hub is None:
            raise ApiError(503, "stream hub is not running")
        viewer = self._viewer()      # a bad limit takes no line
        self._drm_ended()   # the device's protected play is over: its place can be this tune's
        # One attempt says both: the session, or why there is none (every line taken is the stream limit).
        session, full = hub.view(uuid, self.client_address[0], self.headers.get("User-Agent", ""),
                                 as_sent=self.query.get("as_sent") == "1", who=self._who())
        if session is None:
            if full:
                return self._stream_limit()
            raise ApiError(503, "channel unavailable: unknown, disabled, or no free provider line")
        if on_tuned is not None:
            on_tuned()
        session.limit_by(viewer, self.app.limit_of)
        session.device = self.device and self.device["id"]
        self.close_connection = True
        sent = 0
        # A DVR that vanishes without closing the socket must not hold the line forever.
        self._stream_socket()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.flush()
            session.client_gone = self._client_gone
            small = False
            for chunk in session.iter_bytes():
                if not chunk:
                    continue
                if session.limit and not small:    # from the start, or once Settings limit it
                    small = True   # the engine sees a slow viewer by its own writes waiting: not behind seconds of video held here
                    try:
                        self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, LIMITED_SEND_BUFFER)
                    except OSError:
                        pass
                self._send_live(chunk)
                sent += len(chunk)
                if self.media_token:   # one request can outlast it: still a use, so the player's reconnect is let in
                    self.app.media_uses.allow(self.media_token, float("inf"))
        except DISCONNECT_ERRORS:
            pass
        except OSError as exc:
            log.debug("stream client %s went away: %s", self.client_address[0], exc)
        finally:
            try:
                session.close()
            except Exception:  # noqa: BLE001
                log.exception("error closing session for %s", uuid)
            log.debug("stream %s to %s ended after %d bytes", uuid, self.client_address[0], sent)

    # -- any clear stream as HLS, cut from the shared stream (app/hlscut.py)

    def _who(self):
        """Whose player this is: the coax device, else who is signed in on which machine."""
        return self.device["id"] if self.device else (self.user, self.client_address[0])

    def _cut_hub(self, uuid):
        if self.app.limit_of(*self._viewer()):
            raise ApiError(404, "a quality limit applies: this channel plays only as MPEG-TS, at /stream/%s.ts" % uuid)
        if self.app.hub is None:
            raise ApiError(503, "stream hub is not running")
        return self.app.hub

    def h_stream_live(self, uuid):
        from app.guide import output as _output
        hub = self._cut_hub(uuid)
        if self.device and not self.media_token and self.query.get("t") == "1":
            # One t= for the whole play: a segment whose address changes is a new one to a player.
            token = clientapi.mint(self.app.identity["key"], self.device["id"], uuid)
            text = _output.master_playlist([], variant="/stream/%s/live.m3u8%s" % (uuid, self._hls_query(token)))
            return self._send_raw(200, text.encode(), "application/vnd.apple.mpegurl")
        self._drm_ended()   # as in h_stream
        cut, full = hub.cut(uuid, self.client_address[0], self.headers.get("User-Agent", ""), self._who())
        if cut is None:
            raise ApiError(503, "channel unavailable: every line is busy (stream limit)" if full else
                           "channel unavailable: unknown, disabled, or no free provider line")
        viewer = cut.viewer
        if viewer is not None and self.device:
            viewer.device = viewer.device or self.device["id"]
        clock = cut.ads.dates_for if self.query.get("ads") == "1" else None
        body = cut.playlist(self._hls_query(self.media_token), clock)
        if cut.refused:
            raise ApiError(415, "this channel's picture is not H.264: it plays only as MPEG-TS, at /stream/%s.ts" % uuid)
        if body is None:
            raise ApiError(503, "channel unavailable: no video yet")
        self._send_raw(200, body.encode(), "application/vnd.apple.mpegurl")

    def h_stream_live_segment(self, uuid, seq):
        seq = int(seq)
        segment = self._cut_hub(uuid).cut_segment(uuid, seq, self._who())
        if segment is None:
            raise ApiError(404, "this segment is gone")
        data, ads = segment
        self._send_raw(200, data, "video/mp2t")
        if self.query.get("ads") in ("1", "marks"):
            ads.sent(seq, data)

    # -- HLS serving over the engine loop's segment store (opted-in direct-HLS lineups)
    #
    # Channels DVR is registered an HLS source whose entries are these coax master playlists.
    # The variant is rendered from the running loop's published segment window (its reserve
    # pre-fetch, failover and feedhealth supervision are unchanged — the loop still fetches
    # ahead into the store); subtitle renditions are forwarded verbatim from the upstream
    # (bridge) master, absolutized. First fetch tunes the channel's HLS session; fetches keep
    # it warm; the hub sweeps it after 30s idle. Non-opted channels 404 here (their TS path
    # is h_stream, untouched).

    def _hls_channel(self, uuid):
        """(channel_cfg, session) for HLS serving, or raise ApiError. Tunes on demand. Every address of the HLS form
        comes through here: it is the source's own video, so a limited request gets none of it."""
        viewer = self._viewer()
        if self.app.limit_of(*viewer):
            raise ApiError(404, "a quality limit applies: this channel plays only as MPEG-TS, at /stream/%s.ts" % uuid)
        hub = self.app.hub
        if hub is None:
            raise ApiError(503, "stream hub is not running")
        self._drm_ended()   # as in h_stream
        session, full = hub.hls_session(uuid, self.client_address[0],
                                        self.headers.get("User-Agent", ""))
        if session is None:
            if full:
                raise ApiError(503, "channel unavailable: every line is busy (stream limit)")
            raise ApiError(404, "no such HLS channel")
        session.hls_viewers[viewer] = time.time()
        if self.device:
            hub.hls_device(session, self.device["id"])
        cfg = self.app.store.get()
        ch = next((c for c in cfg.get("channels") or [] if str(c.get("uuid")) == str(uuid)), None)
        return ch, session

    def _tracks(self, ch, session):
        """(the channel's EXT-X-MEDIA lines with absolute addresses, what to add to the break numbers of their
        playlists). From the master playlist the engine plays: the source can count its breaks from 0 again in each
        session it opens, and a player pairs video and audio by that count. Read here only when the engine has none, or
        plays a backup."""
        from app.guide import output as _output
        cfg, key = self.app.store.get(), getattr(session, "cur_key", None)
        main = _output.main_ref(cfg, ch)[0]
        if main and key and (str(key[0]), str(key[1])) == (str(main.get("provider")), str(main.get("stream_id"))) \
                and _output._hls_main_url(cfg, ch):
            for _ in range(12):     # at a tune the engine has not read it yet
                state = self.app.hub.loop_state(ch.get("id"), getattr(session, "instance", 0))
                if state.get("mst"):
                    lines, at, shift = state["mst"]
                    return self._media_lines(lines, at), shift
                if state and "mst" not in state:
                    break
                time.sleep(0.25)
        elif main and self.app.hub.refusal(main.get("provider"), main.get("stream_id")) == "full":
            return [], 0    # its service is full, which is why another one plays: not one more request to it
        return self._upstream_media_lines(ch), 0

    def _upstream_media_lines(self, ch):
        """EXT-X-MEDIA SUBTITLES and AUDIO lines from the channel's upstream master, URIs
        absolutized, so separate audio renditions keep their language choices too (bridge
        masters mux audio in-band and emit no AUDIO lines, so bridge channels are unaffected).

        The loop still stores the one variant playlist it plays; these are the source's own
        addresses, see h_stream_master for who gets them. Cached 5s per URL (playlist
        polls are frequent; the rendition set changes rarely). Any failure degrades to no
        renditions — the variant still plays."""
        from app.guide import output as _output
        cfg = self.app.store.get()
        url = _output._hls_main_url(cfg, ch) if ch else ""
        if not url:
            return []
        cache = getattr(self.app, "_hls_subs_cache", None)
        if cache is None:
            cache = self.app._hls_subs_cache = {}
        hit = cache.get(url)
        if hit and time.time() - hit[0] < 5:
            return hit[1]
        lines = []
        try:
            # As every provider request: coax's user agent and the provider's route (never the home address
            # for a provider behind the VPN), an overall deadline, and the answer closed.
            from app.providers import net as _net
            provider = main_provider(cfg, ch)
            deadline = time.monotonic() + 5
            r = _net.get(url, provider, stream=True, label="master playlist", deadline=deadline)
            try:
                text = _net.read_body(r, deadline, "master playlist", limit=1 << 20).decode("utf-8", "replace")
                at = getattr(r, "url", None) or url   # it can have been moved: its addresses are beside where it is now
            finally:
                r.close()
            lines = Handler._media_lines(text.splitlines(), at)
        except Exception:  # noqa: BLE001 - renditions are an enhancement, never fatal
            lines = []
        cache[url] = (time.time(), lines)
        return lines

    @staticmethod
    def _media_lines(text, at):
        """The audio and subtitle EXT-X-MEDIA lines of a master playlist read at `at`, with absolute addresses."""
        from app.guide import output as _output
        lines = []
        for line in text:
            line = line.strip()
            _spans = _output._hls_attr_spans(line[len("#EXT-X-MEDIA:"):]) \
                if line.startswith("#EXT-X-MEDIA:") else {}
            if (_spans.get("TYPE") or ("",))[0] in ("SUBTITLES", "AUDIO"):
                _uri = _spans.get("URI")
                if _uri and _uri[0]:
                    try:
                        abs_uri = urllib.parse.urljoin(at, _uri[0])
                    except ValueError:
                        continue   # a broken address: no such track
                    _off = len("#EXT-X-MEDIA:")
                    _quoted = _off + _uri[1] > 0 and line[_off + _uri[1] - 1] == '"'
                    if '"' in abs_uri or any(ord(c) < 32 or ord(c) == 127 for c in abs_uri):
                        pass   # cannot be represented: drop the rendition
                    elif not _quoted and any(c in abs_uri for c in ',"\t '):
                        # An unquoted URI whose absolute form holds a comma/space must
                        # be quoted, or clients re-split it at the comma.
                        lines.append(line[:_off + _uri[1]] + '"%s"' % abs_uri + line[_off + _uri[2]:])
                    else:
                        lines.append(line[:_off + _uri[1]] + abs_uri + line[_off + _uri[2]:])
                # No URI span: drop the rendition rather than forward a relative URI
                # (it would resolve against the served master and 404).
        return lines

    def _hls_query(self, token, tracks=False):
        """Carry the request for ads independently of sign-in: ads=1 for playlist dates, ads=marks for none. With audio
        tracks of its own a channel gets none: their playlists have no dates, and Kodi stopped for good on such a pair."""
        ads = self.query.get("ads")
        parts = ["ads=marks" if tracks else "ads=" + ads] if ads in ("1", "marks") else []
        if token:
            parts.append("t=" + token)
        return "?" + "&".join(parts) if parts else ""

    def h_stream_master(self, uuid):
        from app.guide import output as _output
        ch, session = self._hls_channel(uuid)
        # State/store bind to the serving session's instance (its own loop state file
        # and store dir), never to whatever session happens to be newest.
        state = self.app.hub.loop_state(ch.get("id"), getattr(session, "instance", 0))
        if self.query.get("ads") in ("1", "marks"):
            self.app.hub.hls_timeline(session, state)
        token = self.media_token
        if not token and self.device and self.query.get("t") == "1":
            token = clientapi.mint(self.app.identity["key"], self.device["id"], uuid)
        media, shift = self._tracks(ch, session)
        if not self.trusted:   # all but a machine at home without a sign-in, such as Channels DVR
            # The source's own addresses can hold its login, and can be out of reach away from home: coax's instead.
            media = self.app.renditions.tracks(uuid, media, self._origin(ch), token and "?t=" + token, shift)
        query = self._hls_query(token, tracks=bool(_output._media_groups(media, "AUDIO")))
        desc = (ch.get("video") or {}) if isinstance(ch.get("video"), dict) else {}
        res = ""
        if desc.get("width") and desc.get("height"):
            res = "%sx%s" % (desc["width"], desc["height"])
        body = _output.master_playlist(media, bandwidth=desc.get("bandwidth") or 0,
                                       resolution=res, variant="/stream/%s/variant.m3u8%s" % (uuid, query))
        self._send_raw(200, body.encode(), "application/vnd.apple.mpegurl")

    def h_stream_variant(self, uuid):
        from app.guide import output as _output
        ch, session = self._hls_channel(uuid)
        # Cold start: the loop tunes on the master fetch just before this one and may not
        # have stored a segment yet. Channels DVR treats a 503 on the FIRST variant fetch
        # as fatal (transcoder session aborted — "transcoder error" in the client), while
        # an empty-but-valid playlist simply retried to life. Wait briefly for the first
        # segments, then serve empty (never 503) so first play cannot die on startup race.
        body = None
        state = {}
        for _ in range(16):
            state = self.app.hub.loop_state(ch.get("id"), getattr(session, "instance", 0))
            # The same token each time: a segment whose address changes is a new one to a player.
            query = self._hls_query(self.media_token)
            clock = None
            mode = self.query.get("ads")
            if mode in ("1", "marks"):
                def clock(rows, run):
                    return self.app.hub.hls_timeline(session, state).window(rows, run, mode == "1")
            body = _output.variant_playlist(state, query, clock)
            if body is not None:
                break
            time.sleep(0.5)
        if body is None:
            # The loop's target duration when its state already says one (a short-segment feed must not
            # announce 6, then 2 in the next playlist — #48 review); 6 while nothing is known.
            try:
                target = max(1, int(state.get("tgt") or 6))
            except (TypeError, ValueError, OverflowError):
                target = 6
            if target > 3600:
                target = 6
            body = ("#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-TARGETDURATION:%d\n"
                    "#EXT-X-MEDIA-SEQUENCE:0\n" % target)
        self._send_raw(200, body.encode(), "application/vnd.apple.mpegurl")

    def _hls_store_file(self, uuid, name, ctype):
        ch, session = self._hls_channel(uuid)
        hub = self.app.hub
        hub.hls_touch(uuid)
        path = os.path.join(hub.segstore_dir(uuid, getattr(session, "instance", 0)), name)
        asked = self.query.get("ads") in ("1", "marks")
        if asked and name.endswith(".ts"):
            hub.hls_timeline(session).scan(int(name[:-3]), lambda observe: self._send_file(path, ctype, observe=observe))
        else:
            self._send_file(path, ctype)

    def h_stream_seg(self, uuid, seq):
        self._hls_store_file(uuid, "%s.ts" % seq, "video/mp2t")

    def h_stream_init(self, uuid):
        self._hls_store_file(uuid, "init.mp4", "video/mp4")

    def _origin(self, ch):
        """Where _upstream_media_lines' addresses are from, for renditions.Names."""
        cfg = self.app.store.get()
        return (main_provider(cfg, ch) or {}).get("id"), lazy("app.guide.output")._hls_main_url(cfg, ch)

    def h_stream_media(self, uuid, name):
        """A separate audio or subtitle track of the channel: its playlist, or a file that lists (app/renditions.py)."""
        ch, session = self._hls_channel(uuid)
        names = self.app.renditions
        found = names.url(uuid, name)
        if found is None and name.endswith(".m3u8"):   # coax restarted: the player asks for this again, not for the master
            media, shift = self._tracks(ch, session)
            names.tracks(uuid, media, self._origin(ch), shift=shift)
            found = names.url(uuid, name)
        url, origin = found or (None, (None, ""))
        provider = next((p for p in self.app.store.get()["providers"]
                         if p["id"] == origin[0] and p.get("enabled", True) is not False), None)
        if provider is None:
            raise ApiError(404, "no such track")
        is_list = name.endswith(".m3u8")
        from app.guide import output as _output
        state, behind = {}, None
        for _ in range(16 if is_list else 0):   # as the variant does: at a tune the engine has served nothing yet
            state = self.app.hub.loop_state(ch.get("id"), getattr(session, "instance", 0))
            behind = state.get("behind")
            if behind is not None:
                break
            time.sleep(0.5)
        asked = self.headers.get("Range") or ""
        asked = asked if not is_list and re.fullmatch(r"bytes=\d+-\d*", asked) else None
        try:
            code, body, at, part = renditions.read(provider, url, origin[1], renditions.MAX_PLAYLIST if is_list
                                                   else renditions.MAX_SEGMENT, asked)
            if is_list:
                query = self.media_token and "?t=" + self.media_token
                code, part, body = 200, None, names.playlist(uuid, name, body.decode("utf-8", "replace"), at, origin, query,
                                                             behind, _output.served_window(state).get("dseq") if behind is not None else None,
                                                             state.get("sx")).encode()
        except renditions.RenditionError as exc:
            log.warning("channel %s: an audio or subtitle track was not read: %s", ch.get("name") or uuid, exc)
            raise ApiError(exc.status, str(exc))
        self._send_raw(code, body, renditions.TYPES.get(name.rpartition(".")[2], renditions.TYPES["bin"]),
                       {"X-Content-Type-Options": "nosniff", **({"Content-Range": part} if part else {})})

    def _send_raw(self, code, body, ctype, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path, ctype, ranges=False, observe=None):
        """ranges: answer a request for a part of the file with that part."""
        # Open first, size from that fd, stream from the same fd: the engine can evict the
        # file at any moment, and a 200 already sent must never turn into a failed open.
        try:
            f = open(path, "rb")
        except FileNotFoundError:
            raise ApiError(404, "segment not stored (yet)")
        except OSError as exc:
            log.warning("cannot read %s: %s", os.path.basename(path), type(exc).__name__)
            raise ApiError(503, "the file could not be read, try again")
        try:
            size = os.fstat(f.fileno()).st_size
            start, end = 0, size - 1
            part = lazy("app.vodproxy").parse_range(self.headers.get("Range")) if ranges else None
            if part:
                first, last = part
                start = max(0, size - last) if first is None else first
                end = end if first is None or last is None else min(last, end)
                if start > end:
                    return self._send_bytes(416, b"", ctype, {"Content-Range": "bytes */%d" % size,
                                                              "Cache-Control": "no-store"})
            self.send_response(206 if part else 200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(end - start + 1))
            if ranges:
                self.send_header("Accept-Ranges", "bytes")
            if part:
                self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command == "HEAD":
                return
            f.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = f.read(min(left, 1024 * 256))
                if not chunk:
                    break
                self.wfile.write(chunk)
                if observe:
                    observe(chunk)
                left -= len(chunk)
            return left == 0
        finally:
            f.close()

    # -- Xtream Codes output (app/xcapi.py)
    def _xc_login(self, username, password):
        """Check an Xtream Codes login: anything goes on the home network (like every other address there), where an
        app password says whose grants apply and any other login is the default user's, else it must be an account's app password (Settings > Access), never the account's own: an IPTV app puts its
        password in every URL and saved playlist, and the account's own password can change everything in coax.
        Raises ApiError when it is not."""
        if self.via == "local":
            name = self.app.users.check_app(username, password)
            try:
                self._xc_account(self.app.users.get(name) if name else self.app.users.default())
            except (OSError, ValueError):   # users.json cannot be read or written: home stays as open as it was
                log.warning("Xtream Codes: the users cannot be read, so no grants apply at home")
            return
        if self.via != "tunnel":   # port 7780 reached from outside: its stream addresses would be the LAN Base URL
            raise ApiError(401, "away from home, Xtream Codes goes through the Cloudflare Tunnel")
        ip = self.client_address[0]
        # Reserved before the check, refunded on success: parallel bursts cannot each pass the
        # limit together, while many parallel correct app requests never accumulate a count.
        if not self.app.xc_fails.reserve(ip):
            raise ApiError(429, "too many failed sign-ins")
        name = self.app.users.check_app(username, password)   # fast: app passwords are long and random
        if not name:
            self._audit("login_failed", name=self.app.users.find_name(username) or "(unknown)", via_app=True)
            raise ApiError(401, "wrong user name or app password")
        self.app.xc_fails.refund(ip)
        self._xc_account(self.app.users.get(name))   # audit rows name the account

    def _xc_account(self, account):
        if not authmod.role_at_least(account["role"], "viewer"):   # access.py reads an unknown role as unfiltered
            raise ApiError(403, "your account cannot do this")
        self._set_account(account)

    def _xc_config(self):
        cfg = self.app.store.get()
        if any(lu.get("sort") == "provider" for lu in cfg.get("lineups") or []):
            cfg = self.app.with_provider_numbers(cfg)
        return cfg

    def _xc_base(self):
        """Where this app reached coax: the tunnel's address through the tunnel, the secure one on the TLS port (a page
        at https may not load http), else the Base URL."""
        if self.server.tunnel:
            base = (self.app.tunnel.status().get("url") or "") if self.app.tunnel is not None else ""
            if not base.strip():
                raise ApiError(503, "the Cloudflare Tunnel has no address yet; try again once it is connected")
        elif self.server.tls:
            name = self.app.store.get()["home_https"]["hostname"]
            if not name:   # switched off a moment ago
                raise ApiError(409, "The secure address at home is switched off")
            host, _, port = (self.headers.get("Host") or "").strip().lower().partition(":")
            # The port that was asked, where Docker publishes another one. The name is never the caller's.
            base = "https://%s:%s" % (name, port if host == name and port.isdigit() else HTTPS_PORT)
        else:
            base = self.app.store.get()["server"].get("base_url") or ""
        if not base.strip():
            raise ApiError(409, "Set the Base URL in coax Settings first")
        return base.strip().rstrip("/")

    def h_xc_api(self):
        xc = lazy("app.xcapi")
        username, password = self.query.get("username", ""), self.query.get("password", "")
        try:
            self._xc_login(username, password)
        except ApiError as exc:
            if exc.status != 401:
                raise
            return {"user_info": {"auth": 0}}
        action = self.query.get("action", "")
        cfg = self._xc_config()
        if action == "get_live_categories":
            return xc.categories(cfg, self._allowed(cfg))
        if action == "get_live_streams":
            return xc.live_streams(cfg, self.query.get("category_id") or None, self._allowed(cfg))
        if action in ("get_short_epg", "get_simple_data_table"):
            return {"epg_listings": []}
        if action:
            return []     # on demand and series: none over this output
        return xc.login_info(self._xc_base(), username, password, lazy("app.tz").effective(self.app.store.get())[0])

    def h_xc_m3u(self):
        username, password = self.query.get("username", ""), self.query.get("password", "")
        self._xc_login(username, password)
        cfg = self._xc_config()
        text = lazy("app.xcapi").m3u_plus(cfg, self._xc_base(), username, password, self._allowed(cfg))
        self._send_bytes(200, text.encode("utf-8"), "audio/x-mpegurl; charset=utf-8", {"Cache-Control": "no-cache"})

    def h_xc_xmltv(self):
        self._xc_login(self.query.get("username", ""), self.query.get("password", ""))
        cfg = self._xc_config()
        allowed = self._allowed(cfg)
        self.close_connection = True
        self.send_response(200)
        self.send_header("Content-Type", "application/xml; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            lazy("app.xcapi").write_xmltv(cfg, self.wfile.write, allowed)

    def h_xc_live(self, username, password, channel_id):
        self._xc_login(urllib.parse.unquote(username), urllib.parse.unquote(password))
        xc, cfg = lazy("app.xcapi"), self._xc_config()
        ch = xc.find(cfg, channel_id, self._allowed(cfg))
        if ch is None:
            if xc.find(cfg, channel_id) is not None:
                raise ApiError(403, "This channel is not shared with you.")
            raise ApiError(404, "no such channel")
        if self.command == "HEAD":
            return self._send_bytes(200, b"", "video/mp2t", head_only=True)
        if self.via == "local":
            return self.h_stream(ch["uuid"])
        return self.h_stream(ch["uuid"], on_tuned=lambda: self._audit(   # a tune that got no line is no play
            "watch", channel=ch.get("name") or str(ch["id"]), via_app=True))

    # -- HDHomeRun emulation (app/hdhr.py), one device per lineup
    def h_hdhr(self, lineup_id, name, root=False):
        if self.via != "local":    # a tuner on the home network only, even for a signed-in visitor from outside
            raise ApiError(401, "HDHomeRun is for the home network")
        hd = lazy("app.hdhr")
        cfg = self.app.store.get()
        lineup = find_lineup(cfg, lineup_id)
        base = (cfg["server"].get("base_url") or "").strip().rstrip("/")
        if not base:
            raise ApiError(409, "Set the Base URL in coax Settings first")
        if name == "lineup.json":
            return hd.lineup_json(self.app.with_provider_numbers(cfg) if lineup.get("sort") == "provider" else cfg,
                                  lineup["id"], base)
        if name == "lineup_status.json":
            return hd.LINEUP_STATUS
        if name == "device.xml":
            body = hd.device_xml(cfg, lineup, base, root).encode("utf-8")
            return self._send_bytes(200, body, "application/xml; charset=utf-8", {"Cache-Control": "no-cache"})
        return hd.discover(cfg, lineup, base, root)

    def h_hdhr_root(self, name):
        first = lazy("app.hdhr").enabled_lineups(self.app.store.get())
        if not first:
            raise ApiError(404, "no lineup is switched on")
        return self.h_hdhr(first[0]["id"], name, root=True)

    def _stream_limit(self):
        """Send the stream limit clip at its own pace, then end the stream."""
        with open(STREAM_LIMIT_CLIP, "rb") as f:     # read at call time, so a test can shorten the clip's pace
            data = f.read()
        self.close_connection = True
        self._stream_socket()
        rate = len(data) / STREAM_LIMIT_SECONDS
        try:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            start = time.monotonic()
            for at in range(0, len(data), 188 * 348):   # about 64 KB, whole packets
                time.sleep(max(0.0, start + at / rate - time.monotonic()))
                self.wfile.write(data[at:at + 188 * 348])
                self.wfile.flush()
        except DISCONNECT_ERRORS:
            pass
        except OSError as exc:
            log.debug("stream limit clip to %s ended: %s", self.client_address[0], exc)

    def h_vod(self, provider_id, kind, item_id, ext):
        """A movie or episode for a Channels DVR Stream File: the provider's bytes passed through untouched."""
        plays = self.app.vod_plays
        if plays is None:
            raise ApiError(503, "video on demand is not running")
        try:
            self.connection.settimeout(STREAM_CHUNK_TIMEOUT)
        except OSError:
            pass
        plays.serve(self, provider_id, kind, item_id, ext)

    def _send_live(self, chunk):
        """Send a playing stream's bytes. A send that waits looks every second whether the player has closed: its close
        can be all that arrives, and the line would be held until STREAM_CHUNK_TIMEOUT."""
        left, end = memoryview(chunk), time.monotonic() + STREAM_CHUNK_TIMEOUT
        self.connection.settimeout(1.0)
        try:
            while left:
                try:
                    left = left[self.connection.send(left):]
                except TimeoutError:
                    if self._client_gone():
                        raise
                if left and time.monotonic() >= end:
                    raise TimeoutError("the player reads too slowly")
        finally:
            self.connection.settimeout(STREAM_CHUNK_TIMEOUT)

    def _client_gone(self):
        """True when the DVR has closed its end. Used while coax has nothing to send yet, or its send waits."""
        try:
            if isinstance(self.connection, TLSConnection):
                return self.connection.closed_by_peer()
            poll = select.poll()     # select() refuses a descriptor above 1023, which would read as gone
            poll.register(self.connection, select.POLLIN)
            if not poll.poll(0):
                return False
            return self.connection.recv(1, socket.MSG_PEEK) == b""
        except (OSError, ValueError):
            return True

    def h_internal_streams(self, channel_id):
        channel_id = int(channel_id)
        cfg = self.app.store.get()
        channel, _others = self._engine_channels(cfg, channel_id)
        pairs = None
        hub = self.app.hub
        # The exit each stream must leave by, decided per provider: a failover onto another provider's stream is
        # also a change of address, because the route that suits the provider being played is not the one the
        # session tuned on. It comes back with its URL from the same call; absent means "the session's own route",
        # which the engine already has.
        if hub is not None and hasattr(hub, "backup_streams"):
            pairs = hub.backup_streams(channel_id, self._engine_instance())
        elif hub is not None and hasattr(hub, "backup_urls"):
            pairs = [(u, None) for u in hub.backup_urls(channel_id)]
        if pairs is None:
            pairs = [(u, None) for u in fallback_stream_urls(cfg, channel)]
        out = []
        engine = channel_id, self._engine_instance()
        only = hub is not None and hasattr(hub, "passthrough_locked") and (
            hub.passthrough_locked(*engine) or hub.home_full(*engine))
        for u, route in pairs:
            if not u:
                continue
            row = {"url": u}
            if only:
                row["only"] = True                # the engine must not add the stream it was tuned on back
            if route is not None:
                row["socks"] = route              # "" is direct, a real route the engine must honour
            out.append(row)
        return out or ([{"only": True}] if only else [])

    def h_internal_channel(self, channel_id):
        channel, others = self._engine_channels(self.app.store.get(), int(channel_id))
        return {"id": channel["id"], "uuid": channel["uuid"], "name": channel["name"],
                "number": channel["number"], "shared": [c["uuid"] for c in others]}

    def h_internal_viewer(self, key):
        """The shared stream for the engine of one viewer with a quality limit (hub.LimitedEngine)."""
        viewer = self.app.hub and self.app.hub._limited.get(key)
        if not viewer or viewer.over():
            raise ApiError(404, "no such viewer")
        self.close_connection = True
        self._stream_socket()
        try:
            self.send_response(200)
            self.send_header("Content-Type", "video/mp2t")
            self.send_header("Connection", "close")
            self.end_headers()
            for chunk in viewer.tap():
                self.wfile.write(chunk)
        except OSError:
            pass     # its engine ended or was started again

    def _engine_instance(self):
        """Which of a channel's engines asks (Session.engine), or None from one that does not say."""
        said = self.headers.get("X-Coax-Session") or ""
        return int(said) if said.isdigit() else None

    def _engine_channels(self, cfg, channel_id):
        """(the channel an engine started for this one plays for now, the other channels whose viewers it has too). The
        engine keeps its first channel's id when that channel's viewers, or a game channel itself, are gone."""
        hub = self.app.hub
        ids = hub.viewed(channel_id, self._engine_instance()) if hub is not None and hasattr(hub, "viewed") else []
        found = []
        for cid in ids:
            try:
                found.append(find_playable(cfg, cid))
            except ApiError:     # a game past its end is still being watched
                continue
        return (found[0], found[1:]) if found else (find_playable(cfg, channel_id), [])

    # ------------------------------------------------------------ config
    def _config_view(self):
        cfg = self.app.store.masked()
        cfg["plex_available"] = configmod.plex_available()
        if not self.is_admin:
            cfg["xmltv_sources"] = [shown_source(s) for s in cfg["xmltv_sources"]]
            label = self._group_label()
            for provider in cfg["providers"]:
                rename_groups(hide_logins(provider), label)
            for lineup in cfg["lineups"]:
                rename_groups(lineup, label)
            cfg.pop("dvr_collections", None)   # coax's own record, by group name: no page reads it
            cfg.pop("mail", None)   # only an admin's
            logins = lazy("app.guide").Logins(self.app.store.get())   # the masked copy has none to look for
            for channel in cfg["channels"]:
                hide_text_logins(logins, channel, "Channel %s" % channel["id"])
            cfg["logins_hidden"] = True
        return cfg

    @staticmethod
    def _keep_for_admin(body, stored):
        """A settings save by an account below admin (body, changed in place): refuse a delete, a new provider and a
        moved one, and leave out what only an admin changes."""
        body.pop("access", None)
        body.pop("egress", None)   # provider requests, logins included, go through its endpoints
        body.pop("dvr_collections", None)   # not shown to it (_config_view)
        body.pop("recorder", None)   # where recordings are and when they are deleted
        for key, fields in ADMIN_SETTINGS.items():
            if isinstance(body.get(key), dict):
                for field in fields:
                    body[key].pop(field, None)
            else:
                body.pop(key, None)   # null would put the defaults back, the sign-in lost
        for key, what in (("channels", "channel"), ("lineups", "lineup"), ("providers", "provider"),
                          ("xmltv_sources", "guide source")):
            if key not in body:
                continue
            rows = [r for r in body[key] if isinstance(r, dict)] if isinstance(body[key], list) else []
            kept = {str(r.get("id")) for r in rows}
            if any(str(r["id"]) not in kept for r in stored[key]):
                raise ApiError(403, "only an admin can delete a %s" % what)
            old = {str(r["id"]): r for r in stored[key]}
            logins = lazy("app.guide").Logins(stored)
            for row in rows:
                before = old.get(str(row.get("id")))
                if key == "xmltv_sources" and before:
                    keep_source_url(row, before)
                elif key == "channels" and before:
                    keep_text_logins(logins, row, before)
                elif key == "providers":
                    if before is None:
                        raise ApiError(403, "only an admin can add a provider")
                    keep_logins(row, before)

    def h_config_get(self):
        cfg = self._config_view()
        try:
            name, source = lazy("app.tz").effective(self.app.store.get())
            cfg["timezone_effective"] = {"name": name, "source": source, "now": time.strftime("%Y-%m-%d %H:%M %Z")}
        except ApiError:
            pass
        return cfg

    def h_event_leagues(self):
        """The leagues a team group can follow: ESPN's, and TheSportsDB's when its key is set (the key never
        leaves the server). The league list is cached; a first ask waits at most a few seconds for TheSportsDB."""
        schedule = lazy("app.guide.schedule")
        out = [{"id": league, "name": name, "source": "espn"} for league, name in schedule.ESPN_LEAGUES.items()]
        key = str(self.app.store.get().get("thesportsdb_key") or "").strip()
        if key:
            found = schedule.sportsdb_leagues(key)
            out += [{"id": "tsdb:%s" % lid, "name": name, "source": "thesportsdb"}
                    for lid, name in sorted(found.items(), key=lambda kv: (kv[1].lower(), kv[0]))]
        return out

    def h_config_put(self):
        body = self._body_object()

        server = body.get("server") if isinstance(body.get("server"), dict) else None
        if server is not None and not self.is_admin:
            for field in ADMIN_SETTINGS["server"]:
                server.pop(field, None)   # before it is asked below
        if isinstance(body.get("channels_dvr"), dict) and "url" in body["channels_dvr"]:
            body["channels_dvr"]["url"] = fix_url(body["channels_dvr"]["url"])
        if isinstance(body.get("plex"), dict) and "identity_url" in body["plex"]:
            body["plex"]["identity_url"] = fix_url(body["plex"]["identity_url"])
        for dest in ("jellyfin", "emby"):
            if isinstance(body.get(dest), dict):
                if "url" in body[dest]:
                    body[dest]["url"] = fix_url(body[dest]["url"])
                for key in ("folder", dest + "_folder"):   # one spelling, so "is it under this folder" checks agree
                    if isinstance(body[dest].get(key), str) and body[dest][key].strip("/"):
                        body[dest][key] = "/" + body[dest][key].strip().strip("/")
        if server is not None and server.get("port") == TUNNEL_PORT:
            # Refused on save only: a config already on 7781 still starts (main then runs no tunnel, the card says why).
            raise bad_request("Port %d is coax's tunnel port, where every request signs in. Pick another." % TUNNEL_PORT)
        if server is not None and server.get("port") == HTTPS_PORT:
            raise bad_request("Port %d is for coax's secure address at home. Pick another." % HTTPS_PORT)
        if server is not None and "base_url" in server:
            server["base_url"] = fix_url(server["base_url"])
            if not server["base_url"]:
                raise bad_request("Base URL is required: how Channels DVR reaches coax, e.g. http://192.168.1.50:7780")
            check_base_url(server["base_url"])
        access = body.get("access") if self.is_admin and isinstance(body.get("access"), dict) else {}
        if access.get("require_signin_at_home") and self.app.users.empty() \
                and not (self.app.store.get().get("access") or {}).get("require_signin_at_home"):
            raise bad_request("Add an account first: with none, nobody could sign in at home.")
        if "timezone" in body:
            tzname = str(body.get("timezone") or "").strip()
            if tzname and not lazy("app.tz").valid(tzname):
                raise bad_request("unknown time zone %s (use a name like America/New_York)" % tzname)
            body["timezone"] = tzname
        body.pop("events", None)   # the old "Games on team and event channels" choice: read by nothing, never saved
        body.pop("timezone_effective", None)
        body.pop("home_https", None)   # as the tunnel (PUT /api/home-https)
        body.pop("tunnel", None)   # Settings > Access > Tunnel saves it (PUT /api/tunnel), never a whole-config save
        body.pop("sports", None)   # the Sports page saves it (POST /api/sports/pin and /guide), never a whole-config save
        body.pop("plex_available", None)
        body.pop("logins_hidden", None)
        for provider in body["providers"] if isinstance(body.get("providers"), list) else []:
            if isinstance(provider, dict):
                provider.pop("logins_hidden", None)
                rename_groups(provider, self._group_name(provider.get("id")))
        group = self._collection_group()
        for lineup in body["lineups"] if isinstance(body.get("lineups"), list) else []:
            if isinstance(lineup, dict):
                rename_groups(lineup, group)
        if not configmod.plex_available():
            body.pop("plex", None)   # Plex is off (PLEX not set): its saved settings stay as they are
        for src in body.get("xmltv_sources") or []:
            if isinstance(src, dict) and "url" in src:
                src["url"] = fix_url(src["url"])

        def mutate(merged):
            if not self.is_admin:
                self._keep_for_admin(body, merged)
            configmod.unmask(body, merged)
            self._save_mail(body.pop("mail", None), merged["mail"])
            if isinstance(body.get("xmltv_sources"), list):
                gone.update(self._settle_sources(merged, body["xmltv_sources"]))
            for key, value in body.items():
                if key in ("server", "channels_dvr", "plex", "jellyfin", "emby", "gracenote", "access", "quality", "recorder") \
                        and isinstance(value, dict):
                    if not isinstance(merged.get(key), dict):
                        merged[key] = {}
                    merged[key].update(value)
                elif key == "egress" and isinstance(value, dict):
                    # The form owns the settings; the prober owns the measurements. Merging keeps the measured
                    # scores, their history and the last run, so saving Settings does not throw away evidence the
                    # next automatic decision depends on.
                    stored = merged.get("egress") if isinstance(merged.get("egress"), dict) else {}
                    keep = {k: stored[k] for k in ("scores", "checks", "panels", "last_run", "last_error", "automatic")
                            if k in stored}
                    merged["egress"] = dict(value, **keep)
                    # An endpoint the user just removed may still be named by the prober's own `automatic` pick or
                    # by a score. Keeping a dangling reference makes the whole save fail validation, so the form
                    # could not remove an endpoint at all; prune them instead, and the next round re-picks.
                    block = merged["egress"]
                    # A row saved with a new SOCKS or control address keeps its id but is another path: what was
                    # measured belongs to the old listener, so its scores, check, automatic picks and strikes go,
                    # and the next round measures the new one before anything is routed to it on that evidence.
                    from app.egress import _path_of
                    before = {e.get("id"): _path_of(e) for e in (stored.get("endpoints") or []) if isinstance(e, dict)}
                    moved, recheck = set(), set()
                    for e in block.get("endpoints") or []:
                        if not isinstance(e, dict) or e.get("id") not in before:
                            continue
                        socks_now, control_now = _path_of(e)
                        socks_was, control_was = before[e.get("id")]
                        if socks_now != socks_was:
                            # The traffic goes somewhere else: nothing measured on the old listener applies.
                            moved.add(e.get("id"))
                            e["strikes"], e["cooldown_until"] = 0, 0.0
                        else:
                            # Strikes and cooldown are the prober's: the page posts them as they were when it loaded,
                            # so a save would otherwise lift a cooldown a round set since and route tunes into a dead
                            # tunnel. Same path, so the stored values stand.
                            was = next((x for x in stored.get("endpoints") or []
                                        if isinstance(x, dict) and x.get("id") == e.get("id")), {})
                            e["strikes"] = was.get("strikes", 0)
                            e["cooldown_until"] = was.get("cooldown_until", 0.0)
                            if control_now != control_was:
                                recheck.add(e.get("id"))     # another status server: only the check is stale
                    if moved or recheck:
                        block["checks"] = {k: v for k, v in (block.get("checks") or {}).items()
                                           if k not in moved | recheck}
                    if moved:
                        block["automatic"] = {p: e for p, e in (block.get("automatic") or {}).items() if e not in moved}
                        block["scores"] = {p: {e: d for e, d in (row or {}).items() if e not in moved}
                                           for p, row in (block.get("scores") or {}).items()}
                    live = {e.get("id") for e in (block.get("endpoints") or []) if isinstance(e, dict)}
                    from app.egress import DIRECT as _DIRECT
                    allowed = live | {_DIRECT}
                    block["automatic"] = {p: e for p, e in (block.get("automatic") or {}).items()
                                          if e in allowed}
                    block["scores"] = {p: {e: d for e, d in (row or {}).items() if e in allowed}
                                       for p, row in (block.get("scores") or {}).items()}
                    # A hand-made choice naming a removed endpoint is the user's mistake, not the prober's: it
                    # still fails validation so the message can say which provider needs attention.
                elif key in ("version", "next_channel_id", "next_provider_id"):
                    continue
                else:
                    merged[key] = value
        before = self.app.store.get().get("xmltv_sources")
        plex_guide = self.app.store.get().get("plex_guide")
        gracenote_guide = (self.app.store.get().get("gracenote") or {}).get("guide")
        zap2it = self.app.store.get().get("zap2it")
        gone = set()
        self.app.store.update(mutate)
        for source_id in gone:   # only once the save went through
            forget_source_ids(source_id)
        log.info("settings saved")
        self.app.relimit()
        # The Plex guide or the zap2it lineups change what the lineups' XMLTV holds: rebuild it now, not in hours.
        if (self.app.store.get().get("xmltv_sources") != before
                or self.app.store.get().get("plex_guide") != plex_guide
                or self.app.store.get().get("zap2it") != zap2it):
            wake_scheduler(guide=True)
        # Another Gracenote guide picked changes the game channels' descriptions: plan them now, not at the hour.
        if (self.app.store.get().get("gracenote") or {}).get("guide") != gracenote_guide:
            lazy("app.sports.channels").plan(self.app.store.get(), time.time(), self.app.health)    # never raises
        return self._config_view()

    @staticmethod
    def _save_mail(new, block):
        """A settings save's mail block into the stored one (in place). Changed settings need a new test."""
        if not isinstance(new, dict):
            return
        mail = lazy("app.mail")
        before, was_on = mail.digest(block), block["verify_invites"]
        moved = configmod.mail_moved(new, block)
        block.update((k, v) for k, v in new.items() if k in configmod.default_mail() and k != "tested")
        if moved and "password" not in new:   # never send a saved password to a server it was not typed for
            block["password"] = ""
        if "sender" in new:
            try:
                block["sender"] = authmod.Users._check_email(block["sender"])
            except ValueError as exc:
                raise bad_request("From address: %s" % exc)
        changed = mail.digest(block) != before
        if changed:
            block["tested"] = ""
        if block["verify_invites"] is True and not was_on and not mail.ready(block):
            raise bad_request("Send a test first.")

    def h_mail_test(self):
        mail = lazy("app.mail")
        to = self._users_call(authmod.Users._check_email, self._body_object(limit=64 * 1024).get("to"))
        if not to:
            raise bad_request("Enter where to send the test.")
        block = dict(self.app.store.get()["mail"])   # what is sent with is what counts as tested
        if not block["host"] or not block["sender"]:
            raise bad_request("Save a mail server and a From address first.")
        sent = mail.digest(block)

        def record(tested):   # not onto settings saved while the mail was going out: they have their own test
            def mutate(cfg):
                if mail.digest(cfg["mail"]) == sent:
                    cfg["mail"].update(tested=tested)
            self.app.store.update(mutate)
        try:
            mail.send(block, to, "coax test", "This is a test message from coax.")
        except mail.MailError as exc:
            record("")
            log.warning("mail test: %s", exc)
            raise bad_request(str(exc))
        record(sent)
        return {"ok": True}

    @staticmethod
    def _settle_sources(cfg, sources):
        """XMLTV sources saved from Settings: a new source (no id) gets an id never used by a source or provider
        in this config, so it cannot take over a removed source's channels; channels of a removed source lose
        that XMLTV id, as a delete does. Returns the removed source ids."""
        old = {x.get("id") for x in cfg["xmltv_sources"]}
        taken = old | {p["id"] for p in cfg["providers"]} | {s.get("id") for s in sources if isinstance(s, dict)}
        for src in sources:
            if isinstance(src, dict) and not src.get("id"):
                src["id"] = configmod.next_id("x", {t for t in taken if t})
                taken.add(src["id"])
        gone = old - {s.get("id") for s in sources if isinstance(s, dict)}
        for channel in cfg["channels"]:
            if gone and channel["guide"].get("xmltv_provider") in gone:
                channel["guide"]["xmltv_provider"] = ""
                channel["guide"]["xmltv_id"] = ""
        return gone

    # ------------------------------------------------------------ providers
    def _provider_view(self, provider):
        view = configmod.mask_provider(provider)
        entry = None
        try:
            entry = self.app.catalogs.get(provider["id"])
        except ApiError:
            entry = None
        view["catalog"] = ({"fetched_at": entry["catalog"].get("fetched_at"), "streams": len(entry["by_id"]),
                            "groups": len(entry["group_counts"]), "expires": _expiry(entry["catalog"].get("expires"))}
                           if entry else None)
        view["refresh"] = self.app.refresh_status().get(provider["id"])
        if provider.get("type") in ("hdhomerun", "dvrhdhr") and self.app.signals is not None:
            view["signal"] = self.app.signals.provider(provider)
        if provider.get("type") == "hdhomerun":
            view["via_dvr"] = provider["id"] in lazy("app.providers.tuners").via_dvr(self.app.store.get())
        if provider.get("type") == "fastchannels":
            fc = lazy("app.providers.fastchannels")
            view["bridges"] = fc.bridge_rows(provider)
            state = fc.load_state(provider["id"])
            sync = state["sync"]
            view["fc_sync"] = {"at": sync.get("at"), "error": sync.get("error") or "",
                               "enabled": sync.get("enabled") or 0, "disabled": sync.get("disabled") or 0,
                               "owned": sync["owned"] if isinstance(sync.get("owned"), int) else len(state["owned"])}
            errors = (entry["catalog"].get("source_errors") if entry else None) or {}
            if errors and provider.get("enabled", True) is not False:   # only the sources a channel plays from
                used = lazy("app.fcsync").desired(self.app.store.get(), provider["id"])
                groups = {(entry["by_id"].get(sid) or {}).get("group") for sid in used}
                view["source_errors"] = {group: error for group, error in errors.items() if group in groups}
        return view if self.is_admin else rename_groups(hide_logins(view), self._group_label())

    def h_providers_list(self):
        return {"providers": [self._provider_view(p) for p in self.app.store.get()["providers"]]}

    def h_provider_get(self, provider_id):
        return self._provider_view(find_provider(self.app.store.get(), provider_id))

    def _normalize_provider(self, body, existing=None):
        if not isinstance(body, dict):
            raise bad_request("provider must be a JSON object")
        if not self.is_admin:
            if existing is None:   # a new one, or a test of one that is not saved
                raise ApiError(403, "only an admin can add a provider: it needs a login")
            keep_logins(body, existing)
        provider = copy.deepcopy(existing) if existing else configmod.default_provider()
        for key in ("name", "type", "server", "m3u_url", "xmltv_url", "user_agent", "format", "refresh_hours",
                    "auto_add", "groups", "lines", "max_streams", "enabled"):
            if key in body:
                provider[key] = body[key]
        for key in ("name", "server", "m3u_url", "xmltv_url", "user_agent"):
            if isinstance(provider.get(key), str):
                provider[key] = provider[key].strip()
        if isinstance(provider.get("server"), str):
            provider["server"] = fix_url(provider["server"])
            for k in ("m3u_url", "xmltv_url"):
                if provider.get(k):
                    provider[k] = fix_url(provider[k])
        for line in provider.get("lines") or []:
            if isinstance(line, dict) and isinstance(line.get("server"), str):
                line["server"] = fix_url(line["server"])
        if provider.get("type") in ("m3u", "fastchannels", "hdhomerun", "dvrhdhr") and not provider.get("lines"):
            provider["lines"] = [dict(configmod.default_line(), name="Default", max_streams=0)]
        if provider.get("type") == "fastchannels":
            # One unlimited direct HLS line plus independent tuners, no provider-wide cap. The dialog hides these, so values left from another
            # type (an Xtream provider switched to FastChannels) must not cap FastChannels unseen.
            provider["max_streams"], provider["format"] = 0, "hls"
            from app.providers import fastchannels
            lines = [l for l in provider.get("lines") or [] if isinstance(l, dict)]
            keep = [l for l in lines if not fastchannels.is_bridge(l.get("id"))][:1]
            if (existing or {}).get("type") != "fastchannels" or not keep:
                keep = [dict(configmod.default_line(), name="Default")]
            keep[0]["max_streams"] = 0
            bridges = fastchannels.bridge_lines(existing) if (existing or {}).get("type") == "fastchannels" else []
            if "bridges" in body:
                rows = body["bridges"]
                if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                    raise bad_request("bridges must be a list of playlists")
                bridges = normalize_bridges(provider, bridges, rows)
            elif "bridge" in body or "bridge_tunes" in body:
                # The old editor posts its lines and only displays the literal "bridge" ID.
                # If absent, a blank field leaves other tuners alone and a new address adds one.
                # Address-only API edits still operate on the first row.
                slot = 0
                if "lines" in body:
                    slot = len(bridges)
                    if any(l.get("id") == fastchannels.BRIDGE_LINE for l in lines):
                        slot = next((i for i, l in enumerate(bridges) if l["id"] == fastchannels.BRIDGE_LINE), slot)
                bridge = bridges[slot] if slot < len(bridges) else None
                address = body.get("bridge", (bridge or {}).get("server", ""))
                tunes = body.get("bridge_tunes", (bridge or {}).get("max_streams", 1))
                if not isinstance(address, str):
                    raise bad_request("bridge must be an address")
                address = fix_url(address.strip()) if address.strip() else ""
                if address and not re.match(r"^https?://[^/\s]+", address):
                    raise bad_request("the DRM bridge address must start with http:// or https://")
                if address and (isinstance(tunes, bool) or not isinstance(tunes, int) or not 1 <= tunes <= 100):
                    raise bad_request("the DRM bridge tune count must be a whole number from 1 to 100")
                rows = fastchannels.bridge_rows(existing) if bridges else []
                unchanged = bridge and ("bridge" not in body or address == fix_url(bridge["server"]))
                if unchanged:
                    rows[slot]["max_streams"] = tunes
                else:
                    rows[slot:slot + 1] = ([{"url": address + fastchannels.BRIDGE_PLAYLIST, "max_streams": tunes}]
                                           if address else [])
                bridges = normalize_bridges(provider, bridges, rows)
                if address and not unchanged:
                    bridges[slot].update(server=address, playlist=False)
            provider["lines"] = keep + bridges
        if provider.get("type") in ("hdhomerun", "dvrhdhr"):
            # MPEG-TS only, one line; its tuner count is the line's limit (0: a busy tuner answers 503 and coax fails over).
            # dvrhdhr is the same tuner reached through Channels DVR's stream endpoint. The dialog hides these, so
            # values left from another type (an Xtream provider switched over) must not cap it, point the guide
            # elsewhere or leave its one group unselected (Auto-match would never see it).
            # Later edits keep the user's selection, "Select none" included.
            provider["format"], provider["max_streams"], provider["xmltv_url"] = "ts", 0, ""
            if (existing or {}).get("type") not in ("hdhomerun", "dvrhdhr"):
                provider["groups"] = ["HDHomeRun"]
            keep = [l for l in provider.get("lines") or [] if isinstance(l, dict)][:1]
            provider["lines"] = keep if (existing or {}).get("type") in ("hdhomerun", "dvrhdhr") and keep \
                else [dict(configmod.default_line(), name="Tuners", max_streams=0)]
        lines = provider.get("lines")
        if not isinstance(lines, list):
            raise bad_request("lines must be a list")
        old_lines = {l["id"]: l for l in (existing or {}).get("lines", [])}
        used = {l.get("id") for l in lines if isinstance(l, dict) and l.get("id")}
        for index, line in enumerate(lines):
            if not isinstance(line, dict):
                raise bad_request("each line must be an object")
            if not line.get("id"):
                line["id"] = configmod.next_id("l", used)
                used.add(line["id"])
            configmod._fill(line, configmod.default_line())
            if not line.get("name"):
                line["name"] = "Line %d" % (index + 1)
            if line.get("password") == configmod.MASK:
                if line["id"] not in old_lines:
                    raise bad_request("line %s: enter the password" % line["id"])
                line["password"] = old_lines[line["id"]]["password"]
            if isinstance(line.get("username"), str):
                line["username"] = line["username"].strip()
        return provider

    def h_providers_create(self):
        body = self._body_object()

        def mutate(cfg):
            provider = self._normalize_provider(body)
            # Never hand out a deleted provider's id: its cache, Smart Standby records and held suggestions
            # would pass to the new provider.
            taken = {p["id"] for p in cfg["providers"]} | {x["id"] for x in cfg["xmltv_sources"]}
            n = cfg["next_provider_id"]
            while "p%d" % n in taken:
                n += 1
            provider["id"] = "p%d" % n
            cfg["next_provider_id"] = n + 1
            cfg["providers"].append(provider)
            if lazy("app.egress").direct_only(provider):
                # FastChannels and HDHomeRun are on the LAN: never through a proxy (egress.direct_only enforces it).
                cfg.setdefault("egress", {}).setdefault("assignments", {})[provider["id"]] = "direct"
            return provider
        provider = self.app.store.update(mutate)
        log.info("provider %s added", provider["name"])
        wake_scheduler()
        return self._provider_view(provider)

    def h_provider_update(self, provider_id):
        body = rename_groups(self._body_object(), self._group_name(provider_id))

        def mutate(cfg):
            for index, provider in enumerate(cfg["providers"]):
                if provider["id"] == provider_id:
                    updated = self._normalize_provider(body, provider)
                    updated["id"] = provider_id
                    cfg["providers"][index] = updated
                    return provider, updated
            raise not_found("unknown provider %s" % provider_id)
        # Exclude only the commit phase of a catalog refresh, never its network reads.
        from app.providers import catalog
        with catalog.publication_lock:
            before, provider = self.app.store.update(mutate)
            if provider.get("type") == "fastchannels":
                from app.providers import fastchannels
                changed = fastchannels.bridge_settings(before) != fastchannels.bridge_settings(provider)
                moved = before.get("type") == "fastchannels" and fastchannels.base(before) != fastchannels.base(provider)
                if moved:
                    # Another FC server: its channel ids are not the old one's (small integers), so what coax turned on
                    # or resolved there means nothing here; keeping it could turn off a channel the user turned on.
                    with fastchannels.state_lock(provider_id):
                        state = fastchannels.load_state(provider_id)
                        state.update({"owned": [], "resolved": {}, "in_use": [], "drm": {}, "bridged": {}, "bridge_lines": {},
                                      "bridge_spare": {},
                                      "server": fastchannels.base(provider)})
                        fastchannels.new_server(provider_id)   # a sync or DRM mark still running for the old one is dropped
                        fastchannels.save_state(provider_id, state)
                        fastchannels.forget_bridged(provider_id)
                    log.info("provider %s points at another FastChannels server; its sync state was reset", provider_id)
                elif changed:
                    fastchannels.retain_routes(before, provider)
                if moved or changed:
                    with self.app.refresh_lock:
                        if provider_id in self.app.refreshing:
                            self.app.refresh_pending.add(provider_id)
        self.app.catalogs.invalidate(provider_id)
        return self._provider_view(provider)

    def h_provider_delete(self, provider_id):
        force = self.query.get("force") in ("1", "true", "yes")

        def mutate(cfg):
            find_provider(cfg, provider_id)
            users = [c for c in cfg["channels"] if any(r["provider"] == provider_id for r in c["streams"])]
            if users and not force:
                raise ApiError(409, "%d channels use streams from this provider; remove them first or delete "
                               "with ?force=1 to detach those streams" % len(users))
            for channel in users:
                channel["streams"] = [r for r in channel["streams"] if r["provider"] != provider_id]
            for channel in cfg["channels"]:
                if channel["guide"].get("xmltv_provider") == provider_id:
                    channel["guide"]["xmltv_provider"] = ""
                    channel["guide"]["xmltv_id"] = ""   # as an XMLTV source delete does
            cfg["providers"] = [p for p in cfg["providers"] if p["id"] != provider_id]
            # Never re-enable what the user disabled; name the channels left with nothing they may play.
            stuck = [c["name"] for c in users if c["streams"] and all(r.get("disabled") for r in c["streams"])]
            return len(users), stuck
        detached, stuck = self.app.store.update(mutate)
        self.app.catalogs.invalidate(provider_id)
        self.app.ondemand_titles.forget(provider_id)
        self.app.ondemand_episodes.forget(provider_id)

        def drop_provider(pending):
            changed = False
            for item in pending.values():
                kept = [b for b in item.get("backups") or [] if b.get("provider") != provider_id]
                if len(kept) != len(item.get("backups") or []):
                    item["backups"], changed = kept, True
            return changed
        self.app.edit_held(drop_provider)   # held backups from it could never be saved
        log.info("provider %s deleted", provider_id)
        if self.app.vod is not None:
            self.app.vod.request()   # takes its movies and series out of Channels DVR
        return {"deleted": provider_id, "channels_detached": detached, "only_disabled_streams": stuck}

    def h_providers_test_unsaved(self):
        body = self._body_object()
        existing = None
        if body.get("id"):
            try:
                existing = find_provider(self.app.store.get(), body["id"])
            except ApiError:
                existing = None
        provider = self._normalize_provider(body, existing)
        return test_provider(provider)

    def h_provider_test(self, provider_id):
        # Test runs in this thread (an M3U test downloads the whole playlist), so one at a time per provider:
        # repeated clicks must not park handler threads on the same slow download.
        with self.app.testing_lock:
            if provider_id in self.app.testing:
                return {"ok": False, "message": "a test is already running for this provider"}
            self.app.testing.add(provider_id)
        try:
            return test_provider(copy.deepcopy(find_provider(self.app.store.get(), provider_id)))
        finally:
            with self.app.testing_lock:
                self.app.testing.discard(provider_id)

    def h_provider_refresh(self, provider_id):
        body = self._body() or {}
        wait = self.query.get("wait") in ("1", "true") or (isinstance(body, dict) and body.get("wait") is True)
        return self.app.start_refresh(provider_id, wait=wait)

    def h_provider_groups(self, provider_id):
        provider = find_provider(self.app.store.get(), provider_id)
        entry = self.app.catalogs.get(provider_id)
        selected, label = set(provider["groups"]), self._group_label()
        tags = provider.get("event_groups") or {}
        # A tag on a deselected group the catalog no longer lists is listed too, so the dialog shows it and can
        # remove it; a save that leaves it alone keeps it for when the group comes back.
        tv_only = set(provider.get("tv_only_groups") or [])
        if not entry:
            groups = [{"name": g, "count": 0, "selected": True, "event": tags.get(g),
                       "tv_only": g in tv_only} for g in provider["groups"]]
            groups += [{"name": g, "count": 0, "selected": False, "event": tags[g],
                        "tv_only": g in tv_only}
                       for g in sorted(tags) if g not in selected]
            groups += [{"name": g, "count": 0, "selected": False, "event": None, "tv_only": True}
                       for g in sorted(tv_only) if g not in selected and g not in tags]
            for g in groups:
                g["name"] = label(g["name"])
            return {"provider": provider_id, "fetched_at": None, "groups": groups}
        names = list(entry["catalog"].get("groups") or [])
        seen = set(names)
        names += sorted(g for g in entry["group_counts"] if g not in seen)
        names += [g for g in provider["groups"] if g not in seen and g not in entry["group_counts"]]
        known = set(names)
        names += sorted(g for g in set(tags) | tv_only if g not in known)
        if provider.get("type") == "fastchannels":   # the order of the selected groups is Auto-match's (own_group_first)
            names = [g for g in provider["groups"] if g in set(names)] + [g for g in names if g not in selected]
        groups = [{"name": g, "count": entry["group_counts"].get(g, 0), "selected": g in selected,
                   "event": tags.get(g), "tv_only": g in tv_only} for g in names]
        # What an untagged group's names look like (events.suggest_group): shown as a suggestion, never saved here.
        by_group = {}
        for s in entry["catalog"].get("streams") or []:
            by_group.setdefault(s.get("group") or "", []).append(s.get("name") or "")
        events, memo = lazy("app.guide.events"), {}
        for g in groups:
            if g["event"] is None and g["name"] in by_group:
                try:
                    found = events.suggest_group(provider_id, g["name"], by_group[g["name"]], memo=memo)
                except Exception:  # noqa: BLE001 - a suggestion never keeps the dialog from opening
                    log.exception("event group suggestion failed")
                    found = None
                if found:
                    g["suggested"] = found
        for g in groups:
            sign_in = fcsources.settings(provider, g["name"])[1]
            if sign_in:
                g["sign_in"] = sign_in
            g["name"] = label(g["name"])
        return {"provider": provider_id, "fetched_at": entry["catalog"].get("fetched_at"), "groups": groups}

    def h_provider_groups_save(self, provider_id):
        body = rename_groups(self._body_object(), self._group_name(provider_id))
        groups = body.get("groups")
        if not isinstance(groups, list) or not all(isinstance(g, str) for g in groups):
            raise bad_request("groups must be a list of group names")

        tagged = body.get("event_groups")
        if tagged is not None and not isinstance(tagged, dict):
            raise bad_request("event_groups must be an object of group name to tag (null removes a tag)")
        tv_only = body.get("tv_only_groups")
        if tv_only is not None and (not isinstance(tv_only, list) or not all(isinstance(g, str) for g in tv_only)):
            raise bad_request("tv_only_groups must be a list of group names")
        tv_changes = body.get("tv_only_changes", {})
        if "tv_only_changes" in body and "tv_only_groups" in body:
            raise bad_request("Send either tv_only_changes or tv_only_groups")
        if not isinstance(tv_changes, dict) or not all(
                isinstance(g, str) and g.strip() and isinstance(enabled, bool) for g, enabled in tv_changes.items()):
            raise bad_request("tv_only_changes must map nonempty group names to booleans")
        if tagged and any(t is not None for t in tagged.values()) and not self.app.catalogs.get(provider_id):
            # Which channels are in a group comes from the catalog: without one nothing would switch to XMLTV now,
            # and after the next refresh those channels would be event channels still holding a station.
            raise bad_request("Refresh the provider first: coax needs its categories to tag an event group")

        def apply(cfg):
            """Apply the groups and tags to cfg, switch the channels now in an event group to XMLTV, and return
            (tagged count, switched count, channels that lose a station, full guide refresh needed)."""
            from app.guide import events
            provider = find_provider(cfg, provider_id)
            previous = provider.copy()
            provider["groups"] = list(dict.fromkeys(groups))
            if tagged is not None:
                # A change set, not the whole map: a tag the dialog did not change stays as saved, so a dialog
                # opened before another save never drops that save's tags.
                merged = dict(provider.get("event_groups") or {})
                for name, tag in tagged.items():
                    if tag is None:
                        merged.pop(name, None)
                    else:
                        merged[name] = tag
                provider["event_groups"] = configmod.normalize_event_groups(merged)
            if tv_only is not None:
                provider["tv_only_groups"] = list(dict.fromkeys(g.strip() for g in tv_only if g.strip()))
            elif tv_changes:
                # Merge against the latest list so an older dialog preserves edits to other groups.
                flags = dict.fromkeys(provider.get("tv_only_groups") or [], True)
                flags.update((g.strip(), enabled) for g, enabled in tv_changes.items())
                provider["tv_only_groups"] = [g for g, enabled in flags.items() if enabled]
            refresh = _check_tv_only_edits(cfg, provider, previous)
            switched = lost = 0
            for ch in cfg["channels"]:
                if not events.event_group(cfg, ch):
                    continue
                guide = ch.setdefault("guide", {})
                if guide.get("station_id"):
                    lost += 1
                if guide.get("mode") != "xmltv" or guide.get("station_id"):
                    switched += 1
                guide["mode"] = "xmltv"
                configmod.one_guide(guide)
            return len(provider.get("event_groups") or {}), switched, lost, refresh

        if self.query.get("dry_run") in ("1", "true"):
            lost = apply(copy.deepcopy(self.app.store.get()))[2]
            return {"switch_to_xmltv": lost}
        tagged_count, switched, _, refresh = self.app.store.update(apply)
        if refresh:
            # An events-only rewrite cannot restore ordinary programmes that were filtered out.
            wake_scheduler(guide=True)
        log.info("provider %s: %d groups selected, %d event groups, %d channels switched to XMLTV",
                 provider_id, len(groups), tagged_count, switched)
        out = self.h_provider_groups(provider_id)
        out["switched_to_xmltv"] = switched
        return out

    def h_provider_sources(self, provider_id):
        """The FastChannels sources for the Limits page: how each signs in, its limit and what plays from it now."""
        provider = find_provider(self.app.store.get(), provider_id)
        if provider.get("type") != "fastchannels":
            raise bad_request("only a FastChannels provider has sources")
        entry = self.app.catalogs.get(provider_id)
        counts = entry["group_counts"] if entry else {}
        names = list(dict.fromkeys(list(provider["groups"]) + list(counts)))
        hub, saved, rows = self.app.hub, provider.get("sources") or {}, []
        logins = None if self.is_admin else lazy("app.guide").Logins(self.app.store.get())
        for name in names:
            key, kind, limit = fcsources.settings(provider, name)
            if key and not any(row["key"] == key for row in rows):
                rows.append({"key": key, "name": name, "kind": kind, "limit": limit, "changed": key in saved,
                             "channels": counts.get(name, 0), "selected": name in provider["groups"],
                             "playing": [text if logins is None else logins.text(text) or "unnamed channel"
                                         for text in (hub.on_source(provider, key) if hub is not None else [])]})
        return {"provider": provider_id, "sources": rows, "order": fcsources.fill_order(provider)}

    def h_provider_sources_save(self, provider_id):
        """{"changes": {source: {"kind", "limit"} or null for the defaults}, "order": [source]}: merged into what is saved."""
        body = self._body_object()
        changes, order = body.get("changes", {}), body.get("order")
        if not isinstance(changes, dict) or not all(
                name.strip() and (saved is None or isinstance(saved, dict) and saved and not set(saved) - {"kind", "limit"})
                for name, saved in changes.items()):
            raise bad_request("changes must map a source to its kind and limit, or to null")
        if order is not None and (not isinstance(order, list) or not all(isinstance(name, str) for name in order)
                                  or sorted(order) != sorted(fcsources.FILL)):
            raise bad_request("order must list each of: " + ", ".join(fcsources.FILL))

        def mutate(cfg):
            provider = find_provider(cfg, provider_id)
            if provider.get("type") != "fastchannels":
                raise bad_request("only a FastChannels provider has sources")
            sources = dict(provider.get("sources") or {})
            for name, saved in changes.items():
                name = fcsources.key(name)
                if saved is None:
                    sources.pop(name, None)
                else:
                    sources[name] = {**sources.get(name, {}), **saved}
            provider["sources"] = sources
            if order is not None:
                provider["source_order"] = order
        self.app.store.update(mutate)
        return self.h_provider_sources(provider_id)

    def h_provider_vod(self, provider_id):
        """The provider's movie and series groups with counts and picks, and the state of its Channels DVR library.
        ?refresh=1 downloads the lists first (the first time the dialog opens on an Xtream provider)."""
        from app.providers import vod as vodcat
        provider = find_provider(self.app.store.get(), provider_id)
        counts = vodcat.summary(provider_id)
        if provider["type"] == "xtream" and (counts is None or self.query.get("refresh") in ("1", "true")):
            try:
                vodcat.refresh(provider)
            except Exception as exc:  # noqa: BLE001 - shown in the dialog
                from app.providers.net import redact, secrets_of
                raise ApiError(502, "could not read the provider's movies and series: %s"
                               % redact(getattr(exc, "args", [exc])[0], secrets_of(provider)))
            counts = vodcat.summary(provider_id)
        counts = counts or {}
        vod = provider.get("vod") or {}
        all_m, all_s = ondemand.vodlib.add_all(provider)
        adding = {"movies": set(all_m), "series": set(all_s)}
        out, label = {"provider": provider_id, "fetched_at": counts.get("fetched_at")}, self._group_label()
        pick_m, pick_s = ondemand.vodlib.picks(provider)
        picked = {"movies": {}, "series": {}}   # group -> hand-picked titles in it
        if pick_m or pick_s:
            titles, _by_key = self.app.ondemand_titles.get(provider_id)
            for t in titles:
                if t.id in (pick_m if t.kind == "m" else pick_s):
                    for g in t.groups:
                        bucket = picked["movies" if t.kind == "m" else "series"]
                        bucket[g] = bucket.get(g, 0) + 1
        for kind in ("movies", "series"):
            chosen = set(vod.get(kind) or [])
            rows = [dict(row, selected=row["name"] in chosen, add_all=row["name"] in adding[kind],
                         picked=picked[kind].get(row["name"], 0)) for row in counts.get(kind) or []]
            rows += [{"name": g, "count": 0, "selected": True, "add_all": g in adding[kind],
                      "picked": picked[kind].get(g, 0)}
                     for g in vod.get(kind) or [] if g not in {r["name"] for r in rows}]
            for row in rows:
                row["name"] = label(row["name"])
            out[kind] = rows
        out["library"] = self.app.vod.status(provider_id) if self.app.vod is not None else None
        return out

    def h_provider_vod_save(self, provider_id):
        """Which of the provider's movie and series groups are available on the On demand page. A group made
        unavailable leaves Channels DVR (its Add all and its hand-picks go); a group made available adds nothing
        by itself: its titles show in the On demand catalog to be picked, or added whole with Add all."""
        body = rename_groups(self._body_object(), self._group_name(provider_id))
        groups = {}
        for kind in ("movies", "series"):
            value = body.get(kind, [])
            if not isinstance(value, list) or not all(isinstance(g, str) for g in value):
                raise bad_request("%s must be a list of group names" % kind)
            groups[kind] = list(dict.fromkeys(value))
        catalog, by_key = self.app.ondemand_titles.get(provider_id)   # before the config is locked

        def mutate(cfg):
            provider = find_provider(cfg, provider_id)
            provider["vod"] = ondemand.apply_availability(ondemand.vodlib.materialize(provider.get("vod")),
                                                          groups, by_key)
        self.app.store.update(mutate)
        log.info("provider %s: %d movie and %d series groups available for video on demand", provider_id,
                 len(groups["movies"]), len(groups["series"]))
        if self.app.vod is not None:
            self.app.vod.request(provider_id, urgent=True)   # a running import must not go on adding what left
        return self.h_provider_vod(provider_id)

    # ------------------------------------------------------------ on demand page
    def _ondemand_providers(self, cfg):
        """Providers with at least one available movie or series group."""
        out = []
        for p in cfg.get("providers") or []:
            m, s = ondemand.vodlib.selected(p)
            if m or s:
                out.append(p)
        return out

    def h_ondemand(self):
        """The page's frame: each provider's available groups (counts, Add all, hand-picks) and library status."""
        cfg = self.app.store.get()
        providers, label = [], self._group_label()
        for p in self._ondemand_providers(cfg):
            titles, _by_key = self.app.ondemand_titles.get(p["id"])
            choices = ondemand.Choices(p)
            plex = ondemand.Choices(p, "plex", cfg)
            jellyfin = ondemand.Choices(p, "jellyfin", cfg)
            emby = ondemand.Choices(p, "emby", cfg)
            present = self.app.vod.present(p["id"]) if self.app.vod is not None else set()
            # (kind, group) -> [titles, picked, in Channels DVR, picked for Plex, in Plex, picked for Jellyfin,
            # in Jellyfin, picked for Emby, in Emby]
            counts = {}
            for t in titles:
                if not choices.offered(t):
                    continue
                via, plex_via, jellyfin_via, emby_via = choices.via(t), plex.via(t), jellyfin.via(t), emby.via(t)
                for g in t.groups:
                    if g not in choices.avail[t.kind]:
                        continue
                    c = counts.setdefault((t.kind, g), [0] * 9)
                    c[0] += 1
                    if via == "pick":
                        c[1] += 1
                    if via and t.key in present:
                        c[2] += 1
                    if plex_via == "pick":
                        c[3] += 1
                    if plex_via:
                        c[4] += 1
                    if jellyfin_via == "pick":
                        c[5] += 1
                    if jellyfin_via:
                        c[6] += 1
                    if emby_via == "pick":
                        c[7] += 1
                    if emby_via:
                        c[8] += 1
            groups = {}
            for kind, name in (("m", "movies"), ("s", "series")):
                order = list(p["vod"].get(name) or []) if isinstance(p.get("vod"), dict) else []
                groups[name] = []
                for g in order:
                    c = counts.get((kind, g), [0] * 9)
                    groups[name].append({"name": label(g), "count": c[0], "picked": c[1], "in_channels": c[2],
                                         "add_all": g in choices.all[kind], "plex_picked": c[3], "in_plex": c[4],
                                         "plex_all": g in plex.all[kind], "jellyfin_picked": c[5],
                                         "in_jellyfin": c[6], "jellyfin_all": g in jellyfin.all[kind],
                                         "emby_picked": c[7], "in_emby": c[8], "emby_all": g in emby.all[kind]})
            providers.append({"id": p["id"], "name": p.get("name") or p["id"],
                              "enabled": p.get("enabled", True) is not False,
                              "has_catalog": bool(titles), "groups": groups,
                              "library": self.app.vod.status(p["id"]) if self.app.vod is not None else None})
        movies_now = 0   # movies coax has in Channels DVR, every provider (the DVR has one movie library)
        if self.app.vod is not None:
            for p in cfg.get("providers") or []:
                movies_now += sum(1 for k in self.app.vod.present(p["id"]) if k.startswith("m:"))
        return {"providers": providers, "running": self.app.vod is not None, "pace": ONDEMAND_PACE,
                "movies_in_channels": movies_now,
                "channels": {"enabled": ondemand.dest_on(cfg, "channels")},
                "plex": {"enabled": configmod.plex_available() and bool((cfg.get("plex") or {}).get("enabled")),
                         "available": configmod.plex_available()},
                "jellyfin": {"enabled": bool((cfg.get("jellyfin") or {}).get("enabled"))},
                "emby": {"enabled": bool((cfg.get("emby") or {}).get("enabled"))}}

    def _ondemand_rows(self, cfg, draft_pending, plex_pending=None, jellyfin_pending=None, emby_pending=None):
        """(provider id, Title, Choices, present, counts, draft changes, Plex Choices, Plex draft changes, Jellyfin
        Choices, Jellyfin draft changes, Emby Choices, Emby draft changes) for every catalog title the filters keep.
        The Content view lists what goes to any destination; the filters picked, add_all, draft, chosen and
        not_added cover every destination, the rest are Channels DVR's own, in_plex is Plex's, in_jellyfin
        Jellyfin's and in_emby Emby's."""
        q = self.query
        plex_pending = plex_pending or {}
        jellyfin_pending = jellyfin_pending or {}
        emby_pending = emby_pending or {}
        view = q.get("view") or "catalog"
        if view not in ("catalog", "content"):
            raise bad_request("view must be catalog or content")
        kind = {"": "", "movies": "m", "series": "s"}.get(q.get("kind") or "", None)
        if kind is None:
            raise bad_request("kind must be movies or series")
        flt = q.get("filter") or ""
        if flt not in ("", "duplicates", "pending", "picked", "add_all", "draft", "chosen", "not_added", "in_channels",
                       "in_plex", "in_jellyfin", "in_emby"):
            raise bad_request("unknown filter")
        wanted, label = q.get("group") or "", self._group_label()
        words = ondemand.query_words(q.get("q") or "")
        logins = None if self.is_admin else lazy("app.guide").Logins(cfg)
        providers = self._ondemand_providers(cfg)
        if q.get("provider"):
            providers = [p for p in providers if p["id"] == q["provider"]]
        out = []
        counts = self._all_counts(cfg, draft_pending)   # copies across every provider: Channels DVR merges them all
        for p in providers:
            pid = p["id"]
            titles, by_key = self.app.ondemand_titles.get(pid)
            choices = ondemand.Choices(p)
            plex = ondemand.Choices(p, "plex", cfg)
            jellyfin = ondemand.Choices(p, "jellyfin", cfg)
            emby = ondemand.Choices(p, "emby", cfg)
            group = wanted
            if wanted and not self.is_admin:
                group = next((g for g in choices.avail["m"] | choices.avail["s"] if label(g) == wanted), None)
                if group is None:   # never looked for as it was sent: a search never tells what a hidden login is
                    continue
            present = self.app.vod.present(pid) if self.app.vod is not None else set()
            changes = draft_pending.get(pid) or {}
            plex_changes = plex_pending.get(pid) or {}
            jellyfin_changes = jellyfin_pending.get(pid) or {}
            emby_changes = emby_pending.get(pid) or {}
            for t in titles:
                if not choices.offered(t) or not ondemand.matches(t, kind, group, words):
                    continue
                # Also as it is shown: a search never tells what a hidden login is.
                if words and logins and not all(w in ondemand.norm("%s %s" % (title_label(logins, t), t.year)) for w in words):
                    continue
                vias = (choices.via(t), plex.via(t), jellyfin.via(t), emby.via(t))
                drafts = (changes.get(t.key, ""), plex_changes.get(t.key, ""), jellyfin_changes.get(t.key, ""),
                          emby_changes.get(t.key, ""))
                if view == "content" and not any(vias) and "add" not in drafts:
                    continue
                if flt:
                    r = ondemand.row(pid, t, choices, present, counts, changes)
                    if flt == "duplicates" and not r["duplicate"]:
                        continue
                    if flt == "pending" and not r["pending"]:
                        continue
                    if flt == "picked" and "pick" not in vias:
                        continue
                    if flt == "add_all" and "all" not in vias:
                        continue
                    if flt == "draft" and not any(drafts):
                        continue
                    if flt == "chosen" and not any(vias):
                        continue
                    if flt == "not_added" and any(vias):
                        continue
                    if flt == "in_channels" and not r["in_channels"]:
                        continue
                    if flt == "in_plex" and not vias[1]:
                        continue
                    if flt == "in_jellyfin" and not vias[2]:
                        continue
                    if flt == "in_emby" and not vias[3]:
                        continue
                out.append((pid, t, choices, present, counts, changes, plex, plex_changes, jellyfin,
                            jellyfin_changes, emby, emby_changes))
        if flt == "duplicates":   # the copies of one title together, best quality first
            rank = {"DV": 0, "4K": 1, "HD": 2}
            out.sort(key=lambda r: (r[1].hay, r[1].dup, rank.get(r[1].quality, 3), r[1].groups, r[0]))   # A to Z
        elif len(providers) > 1:
            out.sort(key=lambda r: -ondemand._num(r[1].added))   # newest first across providers too
        return out

    def _all_counts(self, cfg, draft_pending):
        """{title: copies} over every provider with something available, the draft's adds included."""
        total = {}
        for p in self._ondemand_providers(cfg):
            titles, by_key = self.app.ondemand_titles.get(p["id"])
            changes = draft_pending.get(p["id"]) or {}
            extra = [by_key[k] for k, c in changes.items() if c == "add" and k in by_key]
            for dup, n in ondemand.wanted_counts(titles, ondemand.Choices(p), extra).items():
                total[dup] = total.get(dup, 0) + n
        return total

    def h_ondemand_titles(self):
        """One page of the Catalog (every title of the available groups) or the Content (every title that is or
        will be in Channels DVR, Plex, Jellyfin or Emby, Add all titles included), newest first. ?keys=1 lists every
        selectable key that matches instead (select all across pages), for the destinations in `dest` (a comma list
        of channels, plex, jellyfin and emby; channels when left out): a title that every one of them carries by Add
        all is never selectable."""
        cfg = self.app.store.get()
        d = self.app.ondemand_draft
        with d.lock:
            pending = dict(d.changes("channels"))
            plex_pending = dict(d.changes("plex"))
            jellyfin_pending = dict(d.changes("jellyfin"))
            emby_pending = dict(d.changes("emby"))
        plex_pending, jellyfin_pending, emby_pending = (
            changes if ondemand.dest_on(cfg, dest) else {}   # off: its waiting changes are not shown
            for dest, changes in (("plex", plex_pending), ("jellyfin", jellyfin_pending), ("emby", emby_pending)))
        rows = self._ondemand_rows(cfg, pending, plex_pending, jellyfin_pending, emby_pending)
        if self.query.get("keys") in ("1", "true"):
            dests = [x for x in (self.query.get("dest") or "channels").split(",") if x]
            if not dests or any(x not in ondemand.DESTS for x in dests):
                raise bad_request("dest must be a comma list of channels, plex, jellyfin and emby")
            if "plex" in dests and not configmod.plex_available():
                raise bad_request("Plex is off: set PLEX=1 for coax and the coax-plex container")
            keys = []
            for pid, t, choices, _p, _c, changes, plex, plex_changes, jellyfin, jellyfin_changes, emby, \
                    emby_changes in rows:
                via = {"channels": choices.via(t), "plex": plex.via(t), "jellyfin": jellyfin.via(t),
                       "emby": emby.via(t)}
                if all(via[x] == "all" for x in dests):
                    continue
                key = {"provider": pid, "key": t.key, "via": via["channels"], "draft": changes.get(t.key, "")}
                if "plex" in dests:
                    key.update(plex_via=via["plex"], plex_draft=plex_changes.get(t.key, ""))
                if "jellyfin" in dests:
                    key.update(jellyfin_via=via["jellyfin"], jellyfin_draft=jellyfin_changes.get(t.key, ""))
                if "emby" in dests:
                    key.update(emby_via=via["emby"], emby_draft=emby_changes.get(t.key, ""))
                keys.append(key)
            return {"total": len(keys), "keys": keys}
        offset = parse_int(self.query.get("offset"), "offset", 0, 0)
        limit = parse_int(self.query.get("limit"), "limit", 100, 1, ondemand.MAX_LIMIT)
        label = self._group_label()
        items = [rename_groups(ondemand.row(*r), label) for r in rows[offset:offset + limit]]
        if not self.is_admin:
            logins = lazy("app.guide").Logins(cfg)
            for item, r in zip(items, rows[offset:]):
                item["name"] = title_label(logins, r[1])
        return {"total": len(rows), "offset": offset, "limit": limit, "items": items}

    def h_ondemand_draft_get(self):
        """The unsaved changes, tidied: changes to titles the provider no longer offers are dropped, with a note."""
        cfg = self.app.store.get()
        d = self.app.ondemand_draft
        with d.lock:
            kept, notes = self._tidy_drafts(cfg)
            if any(kept[dest] != d.changes(dest) for dest in ondemand.DESTS):
                try:
                    d.write(kept["channels"], now_iso(), kept["plex"], kept["jellyfin"], kept["emby"])
                except OSError as exc:
                    log.warning("could not save the On demand page's unsaved changes: %s", exc)
            pending = d.changes("channels")
            return {"rev": d.data.get("rev", 0), "pending": pending,
                    "plex": d.changes("plex") if ondemand.dest_on(cfg, "plex") else {},
                    "jellyfin": d.changes("jellyfin") if ondemand.dest_on(cfg, "jellyfin") else {},
                    "emby": d.changes("emby") if ondemand.dest_on(cfg, "emby") else {},
                    "saved_at": d.data.get("saved_at"),
                    "notes": notes, "duplicates": self._draft_duplicates(cfg, pending)}

    def _tidy_drafts(self, cfg):
        """Every destination's stored changes as they can still be saved ({dest: changes}), and the notes on what
        was dropped (Channels DVR's plain, the others named). The caller holds the draft lock."""
        kept, notes = {}, []
        for dest in ondemand.DESTS:
            if not ondemand.dest_on(cfg, dest):
                kept[dest] = self.app.ondemand_draft.changes(dest)   # off: its changes wait, untouched
                continue
            kept[dest], dest_notes = ondemand.tidy(self.app.ondemand_draft.changes(dest), cfg,
                                                   self.app.ondemand_titles, dest)
            notes += dest_notes if dest == "channels" else [ondemand.LABELS[dest] + ": " + n for n in dest_notes]
        return kept, notes

    def _draft_duplicates(self, cfg, pending):
        """How many of the draft's adds are another copy of a title already chosen (on any provider) or added twice."""
        if not any(c == "add" for changes in pending.values() for c in changes.values()):
            return 0
        counts = self._all_counts(cfg, pending)
        n = 0
        for p in cfg.get("providers") or []:
            changes = pending.get(p.get("id")) or {}
            _titles, by_key = self.app.ondemand_titles.get(p["id"])
            n += sum(1 for k, c in changes.items() if c == "add" and k in by_key and counts.get(by_key[k].dup, 0) >= 2)
        return n

    def h_ondemand_draft_put(self):
        """Keep the unsaved changes as they are (never applies them: Save does). `rev` must match the stored one,
        so a stale page (another tab or device) cannot overwrite newer work. `pending` holds the Channels DVR
        changes, `plex` the Plex ones, `jellyfin` the Jellyfin ones and `emby` the Emby ones (any left out: its
        stored changes stay)."""
        body = self._body_object()
        pending, rev = body.get("pending"), body.get("rev")
        if not ondemand.valid_pending(pending):
            raise bad_request("pending must be an object of provider id -> {title key: add or remove}")
        others = {}
        for key in ("plex", "jellyfin", "emby"):
            value = body.get(key)
            if value is not None and not ondemand.valid_pending(value):
                raise bad_request("%s must be an object of provider id -> {title key: add or remove}" % key)
            others[key] = None if value is None else {pid: changes for pid, changes in value.items() if changes}
        cfg = self.app.store.get()
        for key in others:
            if not ondemand.dest_on(cfg, key):
                others[key] = None   # off: its stored changes stay as they are
        if not isinstance(rev, int) or isinstance(rev, bool):
            raise bad_request("rev is required")
        pending = {pid: changes for pid, changes in pending.items() if changes}
        d = self.app.ondemand_draft
        with d.lock:
            if rev != d.data.get("rev", 0):
                raise ApiError(409, "the unsaved changes changed in another window")
            data = d.write(pending, now_iso(), others["plex"], others["jellyfin"], others["emby"])
        return {"rev": data["rev"], "saved_at": data["saved_at"],
                "duplicates": self._draft_duplicates(self.app.store.get(), pending)}

    def h_ondemand_save(self):
        """Apply the unsaved changes: adds become hand-picks (they go to Channels DVR ahead of any Add all import,
        and into coax's Plex server at once, and to Jellyfin's and Emby's folders on their next sync, started now),
        removes leave.
        The draft is cleared."""
        body = self._body_object()
        rev = body.get("rev")
        if not isinstance(rev, int) or isinstance(rev, bool):
            raise bad_request("rev is required")
        d = self.app.ondemand_draft
        with d.lock:
            if rev != d.data.get("rev", 0):
                raise ApiError(409, "the unsaved changes changed in another window")
            cfg = self.app.store.get()
            kept, notes = self._tidy_drafts(cfg)
            results = {dest: {} for dest in ondemand.DESTS}

            saving = [dest for dest in ondemand.DESTS if ondemand.dest_on(cfg, dest)]   # off: its changes wait

            def mutate(c):
                for dest in saving:
                    results[dest].update(ondemand.apply(c, kept[dest], dest))
            if any(kept[dest] for dest in saving):
                self.app.store.update(mutate)
            data = d.write({}, now_iso(), *({} if dest in saving else None for dest in ("plex", "jellyfin", "emby")))
        totals = {dest: (sum(a for a, _r in results[dest].values()), sum(r for _a, r in results[dest].values()))
                  for dest in ondemand.DESTS}
        log.info("On demand: saved %s", ", ".join("%d to add and %d to remove in %s" % (a, r, ondemand.LABELS[dest])
                                                  for dest, (a, r) in totals.items()))
        if self.app.vod is not None:
            for pid in results["channels"]:
                self.app.vod.request(pid, urgent=True)
        if self.app.jellyfin is not None and results["jellyfin"]:
            self.app.jellyfin.request()
        if self.app.emby is not None and results["emby"]:
            self.app.emby.request()
        return {"rev": data["rev"], "added": totals["channels"][0], "removed": totals["channels"][1],
                "plex_added": totals["plex"][0], "plex_removed": totals["plex"][1],
                "jellyfin_added": totals["jellyfin"][0], "jellyfin_removed": totals["jellyfin"][1],
                "emby_added": totals["emby"][0], "emby_removed": totals["emby"][1], "notes": notes}

    def h_ondemand_preview(self):
        """What a change would take out of (or bring into) Channels DVR, counted before the page asks to confirm:
        {provider, add_all: {kind, group, on}} or {provider, available: {movies, series}}. Titles carried on by
        another Add all group or still available are not counted as leaving; episodes are counted where coax has
        read the show's episode list. `add_all.dest` (channels, the default, plex, jellyfin or emby) says which
        destination's Add all; `dest` at the top level picks the destination counted for an availability change."""
        body = self._body_object()
        pid = body.get("provider")
        if not isinstance(pid, str):
            raise bad_request("provider is required")
        change = body.get("add_all")
        avail = body.get("available")
        dest = (change.get("dest") if isinstance(change, dict) else body.get("dest")) or "channels"
        if dest not in ondemand.DESTS:
            raise bad_request("dest must be channels, plex, jellyfin or emby")
        if dest == "plex" and not configmod.plex_available():
            raise bad_request("Plex is off: set PLEX=1 for coax and the coax-plex container")
        cfg = copy.deepcopy(self.app.store.get())
        if not ondemand.dest_on(cfg, dest):
            raise bad_request("%s is switched off in Settings" % ondemand.LABELS[dest])
        provider = find_provider(cfg, pid)
        titles, by_key = self.app.ondemand_titles.get(pid)
        before = ondemand.Choices(provider, dest, cfg)
        if isinstance(change, dict):
            kind, group, on = change.get("kind"), change.get("group"), change.get("on")
            if kind not in ("movies", "series") or not isinstance(group, str) or not isinstance(on, bool):
                raise bad_request("add_all needs kind (movies or series), group and on")
            group = self._group_name(pid)(group)
            try:
                ondemand.set_add_all(cfg, pid, "m" if kind == "movies" else "s", group, on, titles, dest)
            except ValueError as exc:
                raise bad_request(str(exc))
        elif isinstance(avail, dict):
            groups, avail = {}, rename_groups(avail, self._group_name(pid))
            for kind in ("movies", "series"):
                value = avail.get(kind, [])
                if not isinstance(value, list) or not all(isinstance(g, str) for g in value):
                    raise bad_request("%s must be a list of group names" % kind)
                groups[kind] = list(dict.fromkeys(value))
            provider["vod"] = ondemand.apply_availability(ondemand.vodlib.materialize(provider.get("vod")),
                                                          groups, by_key)
        else:
            raise bad_request("add_all or available is required")
        after = ondemand.Choices(find_provider(cfg, pid), dest, cfg)
        m3u = (provider.get("type") or "xtream") != "xtream"
        return ondemand.difference(titles, before, after, self.app.ondemand_episodes.counts(pid, m3u=m3u))

    def h_ondemand_add_all(self):
        """Switch a group's Add all on or off for one destination. Applies at once (the page confirms first):
        {provider, kind, group, on, dest} (dest channels, the default, plex, jellyfin or emby). That destination's unsaved
        changes inside the group are dropped (Add all takes the whole group in, or out); the others' stay."""
        body = self._body_object()
        pid, kind, group, on = body.get("provider"), body.get("kind"), body.get("group"), body.get("on")
        dest = body.get("dest") or "channels"
        if not isinstance(pid, str) or kind not in ("movies", "series") or not isinstance(group, str) \
                or not isinstance(on, bool):
            raise bad_request("provider, kind (movies or series), group and on (true or false) are required")
        if dest not in ondemand.DESTS:
            raise bad_request("dest must be channels, plex, jellyfin or emby")
        if dest == "plex" and not configmod.plex_available():
            raise bad_request("Plex is off: set PLEX=1 for coax and the coax-plex container")
        if not ondemand.dest_on(self.app.store.get(), dest):
            raise bad_request("%s is switched off in Settings" % ondemand.LABELS[dest])
        k = "m" if kind == "movies" else "s"
        find_provider(self.app.store.get(), pid)
        group = self._group_name(pid)(group)
        catalog, by_key = self.app.ondemand_titles.get(pid)   # before the config is locked

        def mutate(cfg):
            find_provider(cfg, pid)
            try:
                ondemand.set_add_all(cfg, pid, k, group, on, catalog, dest)
            except ValueError as exc:
                raise bad_request(str(exc))
        with self.app.ondemand_draft.lock:   # a Save running now cannot add a pick inside the group meanwhile
            self.app.store.update(mutate)
        d = self.app.ondemand_draft
        with d.lock:
            pending = {p: dict(c) for p, c in d.changes(dest).items()}
            mine = pending.get(pid) or {}
            inside = [key for key in mine if key in by_key and by_key[key].kind == k and group in by_key[key].groups]
            if inside:
                for key in inside:
                    mine.pop(key)
                pending = {p: c for p, c in pending.items() if c}
                try:
                    d.write_dest(dest, pending, now_iso())
                except OSError as exc:
                    log.warning("could not save the On demand page's unsaved changes: %s", exc)
        log.info("On demand: Add all %s for %s group %r of provider %s (%s)", "on" if on else "off", kind, group, pid,
                 ondemand.LABELS[dest])
        if self.app.vod is not None and dest == "channels":
            self.app.vod.request(pid, urgent=not on)   # off: a running import stops adding the group's titles
        server = {"jellyfin": self.app.jellyfin, "emby": self.app.emby}.get(dest)
        if server is not None:
            server.request()
        return {"ok": True, "dropped": len(inside)}

    def h_provider_vod_sync(self, provider_id):
        find_provider(self.app.store.get(), provider_id)
        if self.app.vod is None:
            raise ApiError(503, "video on demand is not running")
        self.app.vod.request(provider_id)   # Channels DVR
        # ...and every other destination switched on: Plex's libraries, Jellyfin's and Emby's folders
        if self.app.plex is not None:
            self.app.plex.refresh_library()
        for server in (self.app.jellyfin, self.app.emby):
            if server is not None:
                server.request()
        return {"requested": True}

    # ------------------------------------------------------------ catalog
    def h_catalog_streams(self):
        cfg = self.app.store.get()
        q = self.query
        offset = parse_int(q.get("offset"), "offset", 0, 0)
        limit = parse_int(q.get("limit"), "limit", 100, 1, 1000)
        text = (q.get("q") or "").strip().lower()
        group = q.get("group")
        all_groups = q.get("all_groups") in ("1", "true")
        provider_ids = [q["provider"]] if q.get("provider") else [
            p["id"] for p in cfg["providers"] if p.get("enabled", True) is not False]   # all providers switched on
        used = collections.defaultdict(list)
        for channel in cfg["channels"]:
            for ref in channel["streams"]:
                used[(ref["provider"], ref["stream_id"])].append(channel["id"])
        words = text.split()
        logins, label = None if self.is_admin else lazy("app.guide").Logins(cfg), self._group_label()

        def has_words(stream):
            hay = ("%s %s %s" % (stream.get("name", ""), stream.get("tvg_id", ""), stream.get("stream_id", ""))).lower()
            return all(w in hay for w in words)

        def shown(stream):
            return hide_text_logins(logins, dict(stream), "Stream %s" % stream.get("stream_id"))
        matches = []
        for pid in provider_ids:
            provider = find_provider(cfg, pid)
            entry = self.app.catalogs.get(pid)
            if not entry:
                continue
            selected = set(provider["groups"])
            wanted = {g for g in entry["group_counts"] if label(g) == group} if group else ()
            for stream in entry["catalog"].get("streams") or []:
                stream_group = stream.get("group") or ""
                if group and stream_group not in wanted:
                    continue
                if not all_groups and stream_group not in selected:
                    continue
                # Also as it is shown: a search never tells what a hidden login is.
                if words and not (has_words(stream) and (logins is None or has_words(shown(stream)))):
                    continue
                matches.append((pid, stream))
        page = matches[offset:offset + limit]
        if logins is not None:
            page = [(pid, shown(s)) for pid, s in page]
        items = [{
            "provider": pid, "stream_id": str(s.get("stream_id")), "name": s.get("name", ""),
            "group": s.get("group", ""), "logo": s.get("logo", ""), "tvg_id": s.get("tvg_id", ""),
            "channels": used.get((pid, str(s.get("stream_id"))), []),
            "fc_state": s.get("fc_state") or "", **fcsources.marks(find_provider(cfg, pid), s),
        } for pid, s in page]
        return {"total": len(matches), "offset": offset, "limit": limit, "items": items}

    # ------------------------------------------------------------ channels
    def _channel_view(self, channel, cfg, lineup_map):
        view = copy.deepcopy(channel)
        providers = {str(p["id"]): p for p in cfg.get("providers") or []}
        on = {pid: p.get("enabled", True) is not False for pid, p in providers.items()}
        for ref in view["streams"]:
            ref["provider_off"] = on.get(str(ref["provider"]), True) is False
            entry = None
            try:
                entry = self.app.catalogs.get(ref["provider"])
            except ApiError:
                entry = None
            stream = entry["by_id"].get(ref["stream_id"]) if entry else None
            ref["missing"] = bool(entry) and stream is None
            ref["name"] = stream.get("name", "") if stream else ""
            ref["group"] = stream.get("group", "") if stream else ""
            ref["fc_state"] = (stream.get("fc_state") or "") if stream else ""
            if stream:
                ref.update(fcsources.marks(providers.get(str(ref["provider"])), stream))
            if stream and stream.get("fc_missed") and not (ref["fc_state"] or ref["provider_off"] or ref.get("disabled")
                                                           or channel.get("enabled") is False):
                ref["fc_missed"] = stream["fc_missed"]
        view["missing_streams"] = sum(1 for r in view["streams"] if r["missing"])
        view["provider_num"] = self._provider_num(channel)
        view["lineups"] = lineup_map.get(channel["id"], [])
        if not self.is_admin:
            logins = lazy("app.guide").Logins(cfg)
            hide_text_logins(logins, view, "Channel %s" % channel["id"])
            for ref in view["streams"]:
                hide_text_logins(logins, ref, "Stream %s" % ref["stream_id"])
        return view

    def _provider_num(self, channel):
        return self.app.provider_num(channel)

    def _with_provider_numbers(self, cfg):
        return self.app.with_provider_numbers(cfg)

    def _lineup_map(self, cfg):
        lineup_map = collections.defaultdict(list)
        for lineup in cfg["lineups"]:
            for cid in lineup["channels"]:
                lineup_map[cid].append(lineup["id"])
        return lineup_map

    def h_lineup_view(self):
        """The lineups as Channels DVR gets them, compared with what it has. Only its answer is kept (30 s; a
        failed read for 3 s, so concurrent requests share it), so an edit in coax shows at once."""
        app = self.app
        cfg = app.store.get()
        dvr = lazy("app.channels_dvr")
        url, at, devices, error, gen_used = "", 0, None, "", None
        if dvr.is_on(cfg):
            url = dvr.dvr_url(cfg)

            def fresh(cached):
                # Only a current-generation entry counts: drop_dvr_devices takes no lock, so a push
                # can land between a reader's generation check and its cache assignment. The entry
                # carries the generation it was read at, and this comparison (cache read first, then
                # the generation) makes such a raced entry a miss for the next reader.
                # A failed read is cached for 3 s, half the page's 6 s recheck: concurrent
                # requests share it instead of queueing a fresh read each under the lock, and
                # the next recheck still retries against a recovered DVR.
                return (cached and cached[0] == url and cached[4] == app.dvr_devices_gen
                        and len(cached) > 5 and ((cached[2] is not None and time.monotonic() - cached[5] < 30)
                             or (cached[2] is None and cached[3] and time.monotonic() - cached[5] < 3)))

            cached = app.dvr_devices
            if fresh(cached):
                url, at, devices, error = cached[:4]
                gen_used = cached[4]
            else:
                with app.dvr_devices_lock:    # a second miss waits, then takes the first read's answer
                    cached = app.dvr_devices
                    if fresh(cached):
                        url, at, devices, error = cached[:4]
                        gen_used = cached[4]
                    else:
                        # A push landing during the read bumps the generation: the answer may predate
                        # it, so it is neither cached nor returned as current; read once more (still
                        # under the lock), and report unchecked if a push lands during that read too.
                        for attempt in range(2):
                            gen = app.dvr_devices_gen
                            devices, error = None, ""
                            try:
                                devices = dvr.devices(cfg)
                            except dvr.DvrError as exc:   # the message can hold the address and its login
                                error = lazy("app.guide.dvrguide")._error(exc)
                            at = time.time()
                            if app.dvr_devices_gen == gen:   # no push landed during the read: safe to cache
                                app.dvr_devices = (url, at, devices, error, gen, time.monotonic())
                                gen_used = gen
                                break
                            if attempt == 1:
                                devices, error = None, ""
            cfg = app.store.get()   # edits made while waiting for the read: compare the current config
            if (devices is not None or error) and (not dvr.is_on(cfg) or dvr.dvr_url(cfg) != url):
                # The DVR changed (or switched off) while reading: the answer (or its failure) is
                # another server's, so discard it rather than report it against this config.
                devices, error = None, ""
        view = lazy("app.lineupview").build(cfg, self._picked_catalogs(cfg), devices,
                                            lambda c, _lineup: app.with_provider_numbers(c))
        view.update(checked_at=int(at) if devices is not None else 0, error=error)
        if gen_used is not None and app.dvr_devices_gen != gen_used:
            # A push landed while the rows were built: the comparison (or the cached error) is
            # pre-push, so report the view unchecked (no differences) rather than as current.
            view = lazy("app.lineupview").build(cfg, self._picked_catalogs(cfg), None,
                                                lambda c, _lineup: app.with_provider_numbers(c))
            view.update(checked_at=0, error="")
        cfg = app.store.get()
        if (devices is not None or error) and (not dvr.is_on(cfg) or dvr.dvr_url(cfg) != url):
            # Settings changed while the rows were built: the view compares this config with the
            # old DVR's channels, so report it unchecked like a read from the wrong server.
            view = lazy("app.lineupview").build(cfg, self._picked_catalogs(cfg), None,
                                                lambda c, _lineup: app.with_provider_numbers(c))
            view.update(checked_at=0, error="")
        if not dvr.is_on(cfg):
            view["dvr_off"] = True   # integration switched off: the page clears its comparison instead of going stale
        return self._named(view)     # last: the comparison is of the real names

    def h_channels_list(self):
        cfg = self.app.store.get()
        lineup_map = self._lineup_map(cfg)
        event = self._event_ids(cfg, cfg["channels"])
        views = [self._channel_view(c, cfg, lineup_map) for c in cfg["channels"]]
        for view in views:
            if view["id"] in event:
                view["event"] = True
        # The number Channels DVR sees when a lineup takes a TV provider's numbers: the page shows it beside the
        # channel's own number, which that lineup's playlist never uses.
        by_id = {view["id"]: view for view in views}
        for lineup in cfg["lineups"]:
            if not lineup.get("number_lineup") or lineup.get("enabled") is False:
                continue
            try:   # numbered as its playlist is (lineup_m3u): provider numbers first when it sorts by them
                ncfg = self.app.with_provider_numbers(cfg) if lineup.get("sort") == "provider" else cfg
                rows = lazy("app.guide.output").numbered(ncfg, lineup["id"])
            except Exception:  # noqa: BLE001 - the list still loads with the channels' own numbers
                log.exception("could not number lineup %s for the channel list", lineup["id"])
                continue
            for ch, number, _name in rows:
                view = by_id.get(ch["id"])
                if view is not None and number and "tv_number" not in view and str(number) != str(ch.get("number") or ""):
                    view["tv_number"] = str(number)
                    view["tv_lineup"] = lineup.get("number_lineup_name") or lineup.get("name") or ""
        try:   # flag a saved station that is outside your lineups while one of the same name is in them
            gracenote = lazy("app.guide.gracenote")
            matcher = gracenote.cached_matcher(self._countries(None))
            for view in views if matcher else []:
                if not view.get("logo"):    # shown, never saved: the Logo field stays the channel's own
                    view["station_logo"] = lazy("app.logos").of(cfg, view)
                g = view.get("guide") or {}
                if g.get("mode") == "gracenote" and not view.get("event"):
                    view["guide_doubt"] = gracenote.saved_doubt(matcher, view.get("name") or "", g.get("station_id"))
        except Exception as exc:  # noqa: BLE001 - a hint only; the list never depends on it
            log.warning("channels: guide check failed: %s", exc)
        return {"channels": views, "next_id": cfg["next_channel_id"]}

    def h_channel_get(self, channel_id):
        cfg = self.app.store.get()
        return self._channel_view(find_channel(cfg, int(channel_id)), cfg, self._lineup_map(cfg))

    def _apply_lineups(self, cfg, channel_id, lineups):
        if lineups is None:
            return
        if not isinstance(lineups, list):
            raise bad_request("lineups must be a list of lineup ids")
        wanted = set(lineups)
        known = {l["id"] for l in cfg["lineups"]}
        unknown = wanted - known
        if unknown:
            raise bad_request("unknown lineup %s" % ", ".join(sorted(unknown)))
        # Joining/leaving a lineup can make it split (or stop), which may newly collide with another
        # lineup's DVR source: refuse only a clash this membership change creates. Full clash sets,
        # so a second collision cannot hide behind a first that the lineup already had.
        affected = [l for l in cfg["lineups"] if l.get("enabled", True) is not False
                    and ((l["id"] in wanted) != (channel_id in l["channels"]))]
        before = {l["id"]: lineup_source_clashes(cfg, l) for l in affected}
        for lineup in cfg["lineups"]:
            if lineup.get("enabled", True) is False:
                continue   # switched off: takes no new channels and keeps the ones it has
            if lineup["id"] in wanted and channel_id not in lineup["channels"]:
                lineup["channels"].append(channel_id)
            elif lineup["id"] not in wanted and channel_id in lineup["channels"]:
                lineup["channels"].remove(channel_id)
        for lineup in affected:
            new = lineup_source_clashes(cfg, lineup) - before[lineup["id"]]
            if new:
                clash = sorted(new)[0]
                raise bad_request("this membership change would make lineup %s share Channels DVR source %s "
                                  "with lineup %s; delete one lineup and recreate it under another id"
                                  % (lineup["id"], clash[0], clash[1]))

    def _default_lineups(self, cfg, body):
        if "lineups" in body:
            return body["lineups"]
        lineup = default_lineup(cfg)
        return [lineup["id"]] if lineup else []

    def h_channels_create(self):
        body = self._body_object()
        if "streams" in body:
            body["streams"] = stream_refs(body["streams"])

        def mutate(cfg):
            channel = configmod.new_channel(cfg, body)
            if not channel["number"]:
                channel["number"] = next_free_number(cfg)
            cfg["channels"].append(channel)
            self._apply_lineups(cfg, channel["id"], self._default_lineups(cfg, body))
            return channel
        channel = self.app.store.update(mutate)
        cfg = self.app.store.get()
        return self._channel_view(channel, cfg, self._lineup_map(cfg))

    def h_channel_update(self, channel_id):
        channel_id = int(channel_id)
        body = self._body_object()
        if "streams" in body:
            body["streams"] = stream_refs(body["streams"])
        # Streams playable before this save, by key, captured inside mutate under the config lock: a key
        # with none left after it (newly disabled, or removed) must move any session playing it, as the
        # dedicated Disable route does. Read outside the lock, a concurrent enable would be missed.
        was_playable = set()

        def mutate(cfg):
            channel = find_channel(cfg, channel_id)
            orig_number = number_value(str(channel.get("number") or ""))
            orig_enabled = channel.get("enabled", True) is not False
            orig_lineups = {l["id"] for l in cfg["lineups"] if channel_id in l["channels"]}
            target_lineups = set(orig_lineups)
            if isinstance(body.get("lineups"), list):
                target_lineups |= set(body["lineups"])
            relevant = bool({"number", "enabled", "streams", "lineups"} & body.keys())
            orig_clashes, orig_sent, before_games = _sent_baseline(cfg, channel_id, target_lineups, want_sent=relevant)
            was_playable.update((str(r.get("provider")), str(r.get("stream_id")))
                                for r in lazy("app.providers.tuners").route(cfg, channel["streams"])
                                if not r.get("disabled"))
            if "was_streams" in body:
                # Compare-and-swap for a caller that read the streams it is replacing (the side panel
                # with each edit, the Streams dialog against the list as opened): if they moved since
                # the read, refuse rather than overwrite another surface's edit.
                if stream_sig(channel["streams"]) != stream_sig(stream_refs(body["was_streams"], "was_streams")):
                    raise ApiError(409, "the channel's streams changed since they were read")
            # The compare-and-swap refusal above is scoped to CAS callers (the panel, the Streams
            # dialog); keep-one-enabled applies to every whole-list save, base or not, so a replayed
            # draft (offerUnsaved) cannot strand the channel with no playable stream either. The CAS
            # check itself still needs a base, which a replay cannot supply.
            if "streams" in body \
                    and any(not r.get("disabled") for r in channel["streams"]) \
                    and not any(not r.get("disabled") for r in body["streams"]):
                raise ApiError(400, "keep at least one stream of the channel enabled",
                               {"code": "keep_one_enabled"})
            if not self.is_admin:
                keep_text_logins(lazy("app.guide").Logins(cfg), body, channel)
            for key in ("number", "name", "group", "logo", "enabled", "streams"):
                if key in body:
                    channel[key] = body[key]
            if "guide" in body:
                if not isinstance(body["guide"], dict):
                    raise bad_request("guide must be an object")
                channel["guide"].update(body["guide"])
            self._apply_lineups(cfg, channel_id, body.get("lineups"))
            # Resulting-state guards (shared with stream-orders): a streams-only edit can split a
            # direct-HLS lineup into a source collision, and the resulting enabled channel must
            # not take (or keep, newly sent) a live game's pool number in a lineup sending its
            # own numbers. An unchanged, already-sent channel's own number still saves.
            refusal = _resulting_state_refusal(
                cfg, channel, orig_clashes,
                lambda lid: relevant and (lid not in orig_sent
                                          or number_value(str(channel.get("number") or "")) != orig_number
                                          or not orig_enabled or lid not in orig_lineups),
                before_games=before_games)
            if refusal:
                kind, detail, lineup = refusal
                if kind == "clash":
                    raise bad_request("this save would make lineup %s share Channels DVR source %s with "
                                      "lineup %s; delete one lineup and recreate it under another id"
                                      % (lineup["id"], detail[0], detail[1]))
                raise bad_request("number %s is held by a live game channel in lineup %s"
                                  % (format_number(detail[0]), lineup["id"]))
            return channel
        channel = self.app.store.update(mutate)
        if "streams" in body:
            route = lazy("app.providers.tuners").route(self.app.store.get(), channel["streams"])
            still_playable = {(str(r.get("provider")), str(r.get("stream_id"))) for r in route if not r.get("disabled")}
            hub = self.app.hub
            if hub is not None and hasattr(hub, "feed_disabled"):
                for pid, sid in sorted(was_playable - still_playable):
                    try:
                        hub.feed_disabled(channel_id, pid, sid)
                    except Exception as exc:  # noqa: BLE001 - the save stands; playback moves at retune
                        log.warning("could not move playback off stream %s no longer playable on channel %s: %s",
                                    sid, channel_id, exc)
        cfg = self.app.store.get()
        view = self._channel_view(channel, cfg, self._lineup_map(cfg))
        if ("guide" in body or "logo" in body) and not view.get("logo"):
            view["station_logo"] = lazy("app.logos").of(cfg, view)
        return view

    def h_channel_delete(self, channel_id):
        return self._delete_channels([int(channel_id)])

    def h_channels_bulk_delete(self):
        ids = self._ids(self._body_object())
        return self._delete_channels(ids)

    def _ids(self, body, key="ids", required=True):
        ids = body.get(key)
        if ids is None and not required:
            return None
        if not isinstance(ids, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
            raise bad_request("%s must be a list of channel ids" % key)
        return ids

    def _delete_channels(self, ids):
        def mutate(cfg):
            wanted = set(ids)
            known = {c["id"] for c in cfg["channels"]}
            missing = wanted - known
            if missing:
                raise not_found("unknown channel %s" % ", ".join(str(i) for i in sorted(missing)))
            cfg["channels"] = [c for c in cfg["channels"] if c["id"] not in wanted]
            for lineup in cfg["lineups"]:
                lineup["channels"] = [c for c in lineup["channels"] if c not in wanted]
        self.app.store.update(mutate)
        log.info("deleted channels %s", ", ".join(str(i) for i in ids))
        return {"deleted": ids}

    def h_channels_bulk_add(self):
        body = self._body_object()
        refs = stream_refs(body.get("streams"), "streams")
        if not refs:
            raise bad_request("select at least one stream")
        allow_duplicates = body.get("allow_duplicates") is True
        enabled = body.get("enabled", True)
        if not isinstance(enabled, bool):
            raise bad_request("enabled must be true or false")
        start = body.get("start_number")
        group_override = body.get("group")
        guide_mode = body.get("guide_mode")
        if guide_mode is not None and guide_mode not in configmod.GUIDE_MODES:
            raise bad_request("guide_mode must be one of " + ", ".join(configmod.GUIDE_MODES))
        catalogs = {}
        for ref in refs:
            if ref["provider"] not in catalogs:
                catalogs[ref["provider"]] = self.app.catalogs.get(ref["provider"])

        def mutate(cfg):
            used = {(r["provider"], r["stream_id"]) for c in cfg["channels"] for r in c["streams"]}
            lineups = self._default_lineups(cfg, body)
            number = number_value(start) if start not in (None, "") else None
            if start not in (None, "") and number is None:
                raise bad_request("start_number must be a number")
            created, skipped = [], []
            for ref in refs:
                find_provider(cfg, ref["provider"])
                key = (ref["provider"], ref["stream_id"])
                if key in used and not allow_duplicates:
                    skipped.append(ref)
                    continue
                entry = catalogs.get(ref["provider"])
                stream = entry["by_id"].get(ref["stream_id"]) if entry else None
                if stream is None:
                    stream = {"stream_id": ref["stream_id"], "name": body.get("name") or ""}
                fields = channel_fields_from_stream(
                    ref["provider"], stream, event=in_event_group(find_provider(cfg, ref["provider"]), stream))
                fields["enabled"] = enabled
                if guide_mode is not None:
                    fields["guide"]["mode"] = guide_mode
                if isinstance(group_override, str) and group_override.strip():
                    fields["group"] = group_override.strip()
                channel = configmod.new_channel(cfg, fields)
                if number is None:
                    channel["number"] = next_free_number(cfg)
                else:
                    channel["number"] = format_number(number)
                    number += 1
                cfg["channels"].append(channel)
                self._apply_lineups(cfg, channel["id"], lineups)
                used.add(key)
                created.append(channel["id"])
            return created, skipped
        created, skipped = self.app.store.update(mutate)
        log.info("added %d channels (%d skipped as already present)", len(created), len(skipped))
        return {"created": created, "skipped": skipped}

    def h_channels_bulk_update(self):
        body = self._body_object()
        ids = self._ids(body)
        changes = body.get("set")
        if not isinstance(changes, dict) or not changes:
            raise bad_request("set must be an object with the fields to change")
        allowed = {"enabled", "group", "logo", "guide"}
        extra = set(changes) - allowed
        if extra:
            raise bad_request("bulk update cannot change %s" % ", ".join(sorted(extra)))

        def mutate(cfg):
            affected, before, enabling = [], {}, []
            if changes.get("enabled") is True:
                # Enabling a channel can split its direct-HLS lineup into a source collision, and
                # can send a disabled channel at a live game's number: both refused here too, for
                # every lineup touched (the single-channel save refuses the same).
                idset = set(ids)
                affected = [l for l in cfg["lineups"] if any(cid in l["channels"] for cid in idset)]
                before = {l["id"]: lineup_source_clashes(cfg, l) for l in affected}
                from app.guide import output as _output
                before_games = {}
                for l in affected:
                    try:
                        before_games[l["id"]] = bool(_output.games(cfg, l))
                    except Exception:  # noqa: BLE001 - treated as already eligible
                        before_games[l["id"]] = True
                for cid in ids:
                    ch = find_channel(cfg, cid)
                    if ch.get("enabled", True) is False:
                        enabling.append(ch)
            for cid in ids:
                channel = find_channel(cfg, cid)
                for key, value in changes.items():
                    if key == "guide":
                        if not isinstance(value, dict):
                            raise bad_request("guide must be an object")
                        channel["guide"].update(value)
                    else:
                        channel[key] = value
            for lineup in affected:
                new = lineup_source_clashes(cfg, lineup) - before[lineup["id"]]
                if new:
                    clash = sorted(new)[0]
                    raise bad_request("enabling these channels would make lineup %s share Channels DVR "
                                      "source %s with lineup %s; delete one lineup and recreate it under "
                                      "another id" % (lineup["id"], clash[0], clash[1]))
            if enabling:
                # Per-batch listings/games caches: the game check must not re-list every lineup
                # per enabled channel inside the config lock.
                from app.guide import output as _output
                held_map, listed_map = {}, {}
                for lineup in affected:
                    if not _sends_own_numbers(lineup, cfg):
                        continue
                    try:
                        listed_map[lineup["id"]] = {c["id"] for c in _output.listed_channels(cfg, lineup["id"])}
                        held_map[lineup["id"]] = {number_value(str(n)) for _ch, n, _nm in _output.games(cfg, lineup)}
                    except Exception:  # noqa: BLE001 - a failed lookup must not fail the bulk save
                        log.warning("could not list game channels of lineup %s for a bulk enable", lineup["id"])
                for ch in enabling:
                    value = number_value(str(ch.get("number") or ""))
                    if value is None:
                        continue
                    for lineup in affected:
                        if lineup["id"] in held_map and ch["id"] in lineup["channels"] \
                                and ch["id"] in listed_map.get(lineup["id"], set()) \
                                and value in held_map[lineup["id"]]:
                            raise bad_request("number %s is held by a live game channel in lineup %s"
                                              % (ch.get("number"), lineup["id"]))
                # Enabling can also make a lineup start sending games (an all-HLS lineup gains
                # its split): then every listed channel's stored number is checked, not only
                # the enabling ones.
                for lineup in affected:
                    if before_games.get(lineup["id"], True) or not held_map.get(lineup["id"]):
                        continue
                    try:
                        listed_now = _output.listed_channels(cfg, lineup["id"])
                    except Exception:  # noqa: BLE001 - a failed lookup must not fail the bulk save
                        log.warning("could not list channels of lineup %s for a bulk enable", lineup["id"])
                        continue
                    for listed_ch in listed_now:
                        v = number_value(str(listed_ch.get("number") or ""))
                        if v is not None and v in held_map[lineup["id"]]:
                            raise bad_request("number %s is held by a live game channel in lineup %s"
                                              % (format_number(v), lineup["id"]))
        self.app.store.update(mutate)
        return {"updated": ids}

    def h_providers_reorder(self):
        ids = self._body_object().get("ids")
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids) or len(set(ids)) != len(ids):
            raise bad_request("ids must be a list of provider ids without duplicates")

        def mutate(cfg):
            index = {p["id"]: i for i, p in enumerate(cfg["providers"])}
            missing = [i for i in ids if i not in index]
            if missing:
                raise not_found("unknown provider %s" % ", ".join(missing))
            # The listed providers take the places they already hold, in the new order; any others stay put.
            providers = list(cfg["providers"])
            for place, pid in zip(sorted(index[i] for i in ids), ids):
                providers[place] = cfg["providers"][index[pid]]
            cfg["providers"] = providers
            return [p["id"] for p in providers]
        return {"order": self.app.store.update(mutate)}

    def h_channels_reorder(self):
        body = self._body_object()
        ids = self._ids(body)
        if len(set(ids)) != len(ids):
            raise bad_request("ids contains duplicates")

        def mutate(cfg):
            index = {c["id"]: i for i, c in enumerate(cfg["channels"])}
            missing = [i for i in ids if i not in index]
            if missing:
                raise not_found("unknown channel %s" % ", ".join(str(i) for i in missing))
            # The listed channels take the positions they already occupy, in the new order.
            positions = sorted(index[i] for i in ids)
            by_id = {c["id"]: c for c in cfg["channels"]}
            channels = list(cfg["channels"])
            for position, cid in zip(positions, ids):
                channels[position] = by_id[cid]
            cfg["channels"] = channels
            for lineup in cfg["lineups"]:
                order = {c["id"]: i for i, c in enumerate(channels)}
                lineup["channels"].sort(key=lambda cid: order.get(cid, 1 << 30))
            return [c["id"] for c in channels]
        return {"order": self.app.store.update(mutate)}

    def h_channels_auto_number(self):
        body = self._body_object()
        start = number_value(body.get("start", 1))
        if start is None or start < 0:
            raise bad_request("start must be a positive number")
        step = number_value(body.get("step", 1))
        if step is None or step <= 0:
            raise bad_request("step must be a positive number")
        ids = self._ids(body, required=False)
        only_enabled = body.get("only_enabled") is True

        def mutate(cfg):
            targets = cfg["channels"]
            if ids is not None:
                # Number in the order given: the UI sends channels in the order shown (A to Z, a lineup's order).
                targets = [find_channel(cfg, cid) for cid in dict.fromkeys(ids)]
            if only_enabled:
                targets = [c for c in targets if c["enabled"]]
            # A live game channel's pool number in a shared lineup is held: the page checks it
            # from its lineup view, but a view not yet loaded (or a game that started since it
            # loaded) must not let this save duplicate it.
            held, sent, holders = {}, {}, {}
            target_ids = {c["id"] for c in targets}
            for lineup in cfg.get("lineups") or []:
                # Only a lineup that sends the channels' own numbers can clash with a game pool
                # number: a start number or DVR numbering numbers by position, and a TV lineup
                # does too while its stations read (unread, it sends the stored numbers).
                if not _sends_own_numbers(lineup, cfg):
                    continue
                try:
                    from app.guide import output as _output
                    games = _output.games(cfg, lineup)
                    listed = _output.listed_channels(cfg, lineup["id"])
                    sent[lineup["id"]] = {ch["id"] for ch in listed}
                    # Current holders, read inside the lock: the page's copy may be stale (another
                    # editor moved a channel since the dialog opened), and the server renumbers
                    # against the config as it stands now, not as the page last saw it.
                    holders[lineup["id"]] = {v for v in (number_value(str(ch.get("number") or "")) for ch in listed
                                                         if ch["id"] not in target_ids and ch.get("number"))
                                             if v is not None}
                except Exception:  # noqa: BLE001 - a failed lookup must not fail a renumber
                    log.warning("could not list game channels of lineup %s for auto-number", lineup["id"])
                    games = []
                if games:
                    # By value, not spelling: a game at 6000 also holds a renumber that saves as "6000.0".
                    held[lineup["id"]] = {number_value(str(n)) for _ch, n, _nm in games}
            if held or holders:
                by_lineup = {}
                for lineup in cfg.get("lineups") or []:
                    for cid in lineup.get("channels") or []:
                        by_lineup.setdefault(cid, []).append(lineup["id"])
                assigned = {}   # lineup id -> values already given by this batch (step can round two targets onto one number)
                number = start
                for channel in targets:
                    if channel.get("enabled", True) is False:
                        number += step
                        continue   # a disabled member is sent by no lineup: its own number cannot clash
                    formatted = format_number(number)
                    for lid in by_lineup.get(channel["id"], []):
                        if channel["id"] not in sent.get(lid, set()):
                            continue   # not sent by this lineup (event source, providers off): no clash there
                        if number_value(formatted) in held.get(lid, set()):
                            raise bad_request("number %s is held by a live game channel in lineup %s; "
                                              "start somewhere free" % (formatted, lid))
                        if number_value(formatted) in holders.get(lid, set()):
                            raise bad_request("number %s is already used by another channel in lineup %s; "
                                              "start somewhere free" % (formatted, lid))
                        if number_value(formatted) in assigned.get(lid, set()):
                            raise bad_request("number %s would be given twice in lineup %s; "
                                              "use a step of 0.1 or more" % (formatted, lid))
                        assigned.setdefault(lid, set()).add(number_value(formatted))
                    number += step
            number = start
            result = {}
            for channel in targets:
                channel["number"] = format_number(number)
                result[channel["id"]] = channel["number"]
                number += step
            return result
        numbers = self.app.store.update(mutate)
        return {"numbers": {str(k): v for k, v in numbers.items()}}

    def h_channels_stream_orders(self):
        """Save stream orders the user reviewed. A channel that changed since the preview ("was") is left alone.
        The order only: a playing stream is never switched."""
        items = self._body_object().get("items")
        if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
            raise bad_request("items must be a list of {id, was, streams}")
        self._ids({"ids": [i.get("id") for i in items]})
        if len({i["id"] for i in items}) != len(items):
            raise bad_request("a channel is listed twice")
        items = [(i["id"], stream_refs(i.get("was"), "was"), stream_refs(i.get("streams"))) for i in items]
        # outside the config lock, and only for providers that add a stream or promote one to the
        # head: a pure reorder needs no catalog
        configured = {p["id"] for p in self.app.store.get()["providers"]}
        adding = set()
        for _cid, was, streams in items:
            was_by_provider = {}
            for w in was:
                was_by_provider.setdefault(w["provider"], set()).add(w["stream_id"])
            for r in streams:
                known = was_by_provider.get(r["provider"])
                if known is None or r["stream_id"] not in known:
                    adding.add(r["provider"])
            if streams and (not was or (streams[0]["provider"], streams[0]["stream_id"])
                            != (was[0]["provider"], was[0]["stream_id"])):
                adding.add(streams[0]["provider"])   # only a promoted head needs its catalog read
        def read_catalogs():
            """{provider id: entry} and their stamps, read outside the config lock. An unreadable catalog
            reads as missing (its new streams are refused below); the stamp says whether the entry is current."""
            catalogs, stamps = {}, {}
            for pid in adding & configured:
                try:
                    catalogs[pid] = self.app.catalogs.get(pid)
                except ApiError:
                    log.warning("could not read the catalog of provider %s; its new streams will be refused", pid)
                if catalogs.get(pid) is not None:
                    stamps[pid] = catalogs[pid]["stamp"]
            return catalogs, stamps

        catalogs, stamps = read_catalogs()
        outcome = []   # the mutate's verdict, kept when _NoChange stops the write (all no-ops)

        def key(ref):
            return ref["provider"], ref["stream_id"]

        def mutate(cfg):
            # Inside the same update that saves: a catalog refreshed since the read forces a re-read
            # outside the lock (CatalogChanged), never a save against the stale entry. Checking in a
            # separate update would leave a gap between the check and the write, and would write the
            # config and notify listeners for a check that changes nothing.
            for pid, stamp in stamps.items():
                provider = next((p for p in cfg["providers"] if p["id"] == pid), None)
                if provider is not None and provider.get("enabled", True) is not False \
                        and self.app.catalogs.stamp(pid) != stamp:
                    raise CatalogChanged()
            channels = {c["id"]: c for c in cfg["channels"]}
            # A new ref must come from a provider still switched on, in a group still picked: either can
            # have changed since the preview (the catalogs are read for switched-off providers too).
            picked = {str(p["id"]): {str(g) for g in p.get("groups") or []}
                      for p in cfg["providers"] if p.get("enabled", True) is not False}
            from app.guide import output as _output
            # Per-batch baselines, computed once per lineup: clash sets and listings do not change
            # between items except through this batch's own saves, which the per-item after-checks
            # judge live below. Game eligibility is read once, before any item applies.
            clash_base, listed_base = {}, {}
            before_games = {}
            for _l in cfg["lineups"]:
                try:
                    before_games[_l["id"]] = bool(_output.games(cfg, _l))
                except Exception:  # noqa: BLE001 - treated as already eligible: no transition check
                    before_games[_l["id"]] = True

            def base_clashes(lineup):
                if lineup["id"] not in clash_base:
                    clash_base[lineup["id"]] = lineup_source_clashes(cfg, lineup)
                return clash_base[lineup["id"]]

            def base_listed(lineup):
                if lineup["id"] not in listed_base:
                    try:
                        listed_base[lineup["id"]] = {ch["id"] for ch in _output.listed_channels(cfg, lineup["id"])}
                    except Exception:  # noqa: BLE001 - treated as sent, like the PUT guard's baseline
                        log.warning("could not tell whether lineup %s sends a channel for a stream order",
                                    lineup["id"])
                        listed_base[lineup["id"]] = None
                return listed_base[lineup["id"]]

            updated, stale = [], []
            for cid, was, streams in items:
                channel = channels.get(cid)
                if channel is None or stream_sig(channel["streams"]) != stream_sig(was):
                    stale.append(cid)     # changed since the preview, a stream disabled among them included
                    continue
                have, copies = {}, {}
                for r in channel["streams"]:
                    copies.setdefault(key(r), []).append(r)
                    if key(r) not in have or not r.get("disabled"):
                        have[key(r)] = r    # a stored duplicate: the enabled copy wins, so the channel keeps playing
                wanted = [key(r) for r in streams]
                if len(set(wanted)) != len(wanted):
                    stale.append(cid)     # a duplicated key is a malformed order for this channel alone
                    continue
                if not set(have) <= set(wanted):
                    stale.append(cid)     # a current stream is missing from the order: changed since the preview
                    continue
                station = str((channel.get("guide") or {}).get("station_id") or "").strip()
                if any(not catalogs.get(pid) or sid not in catalogs[pid]["by_id"]
                       or catalogs[pid]["by_id"][sid].get("fc_state")
                       or not station
                       or str(catalogs[pid]["by_id"][sid].get("station_id") or "").strip() != station
                       or str(catalogs[pid]["by_id"][sid].get("group") or "") not in picked.get(pid, set())
                       or in_event_group(next((p for p in cfg["providers"] if p["id"] == pid), {}),
                                         catalogs[pid]["by_id"][sid])
                       for pid, sid in set(wanted) - set(have)):
                    stale.append(cid)     # a new stream vanished, became unplayable (fc_state), its group became an
                    continue              # event group or stopped being picked, or its station is not the channel's
                                        # guide station any more (changed since the preview); existing streams may
                                        # still reorder
                if streams and (not channel["streams"] or key(streams[0]) != key(channel["streams"][0])):
                    # A head this order promotes (attached or new) must still be able to play
                    # first: its provider switched off, the stream gone from a readable catalog,
                    # or FastChannels blocking it since the preview all make the promotion stale.
                    # An unchanged head is not re-judged by a reorder, and a disabled stored copy
                    # is the user's recorded order, not drift, so it is not refused here.
                    hpid, hsid = key(streams[0])
                    prov = next((p for p in cfg["providers"] if p["id"] == hpid), None)
                    catalog_entry = catalogs.get(hpid)
                    entry = (catalog_entry or {}).get("by_id", {}).get(hsid)
                    if prov is None or prov.get("enabled", True) is False \
                            or (catalog_entry is not None and entry is None) \
                            or (entry is not None and entry.get("fc_state")):
                        stale.append(cid)
                        continue
                # Every stored copy survives the reorder: a duplicated key expands to all its copies,
                # enabled first (a promoted head still plays) and disabled ones kept behind them.
                saved = []
                for r in streams:
                    if key(r) in copies:
                        saved.extend(sorted(copies[key(r)], key=lambda x: bool(x.get("disabled"))))
                    else:
                        saved.append({"provider": r["provider"], "stream_id": r["stream_id"]})
                if saved == channel["streams"]:
                    continue   # the order as stored: nothing to write or announce
                # Resulting-state guards (shared with the channel PUT): promoting/adding a stream
                # can split a direct-HLS lineup into a source collision, or newly send the channel
                # at a live game's number. Either makes this channel stale, never a batch failure.
                containing = [l for l in cfg["lineups"] if cid in l["channels"]]
                orig_clashes = {l["id"]: base_clashes(l) for l in containing}
                orig_sent = set()
                for _l in containing:
                    if not _sends_own_numbers(_l, cfg):
                        continue
                    listed_ids = base_listed(_l)
                    if listed_ids is None or cid in listed_ids:
                        orig_sent.add(_l["id"])
                before_streams = channel["streams"]
                # A stored ref keeps its dict ("disabled" survives); a new one is stored clean, never disabled.
                channel["streams"] = saved
                refusal = _resulting_state_refusal(cfg, channel, orig_clashes,
                                                   lambda lid: lid not in orig_sent,
                                                   before_games=before_games)
                if refusal:
                    channel["streams"] = before_streams
                    stale.append(cid)
                    continue
                updated.append(cid)
            if not updated:
                outcome.append({"updated": updated, "stale": stale})
                raise _NoChange    # nothing applied: no config write, no listener broadcast
            return {"updated": updated, "stale": stale}

        try:
            return self.app.store.update(mutate)
        except CatalogChanged:      # a provider refreshed since the catalogs were read: read them again once
            catalogs, stamps = read_catalogs()
            outcome.clear()
            try:
                return self.app.store.update(mutate)
            except _NoChange:
                return outcome[0] if outcome else {"updated": [], "stale": [cid for cid, _w, _s in items]}
        except _NoChange:
            return outcome[0] if outcome else {"updated": [], "stale": [cid for cid, _w, _s in items]}

    def h_channel_feed(self, channel_id):
        """Disable or enable one stream of a channel. Disabling the stream that plays moves playback off it."""
        channel_id = int(channel_id)
        body = self._body_object()
        pid, sid, off = str(body.get("provider") or ""), str(body.get("stream_id") or ""), bool(body.get("disabled"))

        tuners = lazy("app.providers.tuners")
        target = [pid, sid]     # the path in use, set under the lock: health and playback know the stream by it

        def mutate(cfg):
            channel = find_channel(cfg, channel_id)
            key = tuners.keyer(cfg)
            target[:] = key({"provider": pid, "stream_id": sid})
            want = tuple(target)
            refs = [r for r in channel["streams"] if key(r) == want]    # a tuner channel saved twice: both
            if not refs:
                raise bad_request("that stream is not on this channel")
            if off and not any(not r.get("disabled") for r in tuners.route(cfg, channel["streams"]) if key(r) != want):
                raise bad_request("keep at least one stream of the channel enabled")
            # Disabling the main stream can split a direct-HLS lineup into a source collision
            # (the next enabled stream becomes main): refuse under the lock, flag unchanged.
            lineup_ids = {l["id"] for l in cfg["lineups"] if channel_id in l["channels"]}
            orig_clashes, _orig_sent, before_games = _sent_baseline(cfg, channel_id, lineup_ids, want_sent=False)
            for ref in refs:
                if off:
                    ref["disabled"] = True
                else:
                    ref.pop("disabled", None)
            refusal = _resulting_state_refusal(cfg, channel, orig_clashes, lambda lid: False,
                                               before_games=before_games)
            if refusal:
                kind, detail, lineup = refusal
                if kind == "clash":
                    raise bad_request("disabling this stream would make lineup %s share Channels DVR source %s "
                                      "with lineup %s; delete one lineup and recreate it under another id"
                                      % (lineup["id"], detail[0], detail[1]))
                raise bad_request("number %s is held by a live game channel in lineup %s"
                                  % (format_number(detail[0]), lineup["id"]))
            return channel
        channel = self.app.store.update(mutate)
        switched = None
        hub = self.app.hub
        if off and hub is not None and hasattr(hub, "feed_disabled"):
            try:
                switched = hub.feed_disabled(channel_id, *target)
            except Exception as exc:  # noqa: BLE001
                log.warning("could not move playback off disabled stream %s: %s", sid, exc)
        cfg = self.app.store.get()
        view = self._channel_view(channel, cfg, self._lineup_map(cfg))
        view["switched"] = switched
        return view

    def h_channel_switch(self, channel_id):
        """Move a playing channel to another of its streams now."""
        body = self._body_object()
        hub = self.app.hub
        if hub is None or not hasattr(hub, "switch"):
            raise bad_request("nothing is playing")
        try:
            inst = int(body.get("instance") or 0)
            text = hub.switch(int(channel_id), inst, str(body.get("provider") or ""), str(body.get("stream_id") or ""))
        except (LookupError, ValueError, TypeError) as exc:
            raise bad_request(str(exc))
        return {"ok": True, "text": text}

    def h_egress_test(self):
        """Measure every (provider, endpoint) pair now and report the scores.

        Runs in this request on purpose: the user pressed the button and wants the answer. Endpoints are probed
        one at a time and a playing stream is never touched, so a test during playback is safe.
        """
        prober = self.app.egress
        if prober is None:
            raise bad_request("egress probes are not running; restart coax and try again")
        body = self._body_object()
        wanted = body.get("providers")
        provider_ids = [p for p in wanted if isinstance(p, str)] if isinstance(wanted, list) else None
        try:
            report = prober.run_once(provider_ids)
        except Exception as exc:  # noqa: BLE001 - report the failure instead of a 500
            raise bad_request("the measurement failed: %s" % exc)
        # Masked like every other response a page can read: this carries the whole egress block, including every
        # endpoint's control-server key and WARP+ licence, and pressing a button must not hand those to the browser.
        stored = dict(self.app.store.get().get("egress") or {})
        stored["endpoints"] = [configmod.mask_endpoint(e) for e in stored.get("endpoints") or []]
        return {"ok": True, "report": report, "egress": stored}

    def h_egress_endpoint_test(self):
        """Test one endpoint: its Gluetun control server (credentials, tunnel, exit IP) and each provider's path.

        Accepts the row as it stands in the form, so credentials can be tested before they are saved.
        """
        from app import egress as egressmod

        prober = self.app.egress
        if prober is None:
            raise bad_request("egress probes are not running; restart coax and try again")
        body = self._body_object()
        endpoint = body.get("endpoint")
        if not isinstance(endpoint, dict):
            raise bad_request("send the endpoint to test")
        problem = egressmod.validate_endpoint(endpoint)
        if problem:
            raise bad_request(problem)
        endpoint = configmod.unmasked_endpoint(endpoint, self.app.store.get())
        cfg = self.app.store.get()
        providers = [p for p in cfg.get("providers") or [] if p.get("enabled", True)]
        try:
            return {"ok": True, "result": prober.test(endpoint, providers)}
        except egressmod.PathError as exc:
            raise bad_request(str(exc))
        except Exception as exc:  # noqa: BLE001 - report, do not 500
            raise bad_request("the test failed: %s" % exc)

    def h_egress_apply(self):
        """Point one Gluetun endpoint at a country, city or server now, without restarting its container.

        Only server selection is ever written: the provider and the VPN type are read back from the container and
        repeated, never invented. The result is then read again from the control server so the GUI shows what the
        container actually reports rather than what was asked for.
        """
        from app import egress as egressmod

        body = self._body_object()
        endpoint = body.get("endpoint")
        if not isinstance(endpoint, dict):
            raise bad_request("send the endpoint to apply")
        problem = egressmod.validate_endpoint(endpoint)
        if problem:
            raise bad_request(problem)
        if endpoint.get("kind") != "gluetun":
            raise bad_request("only a Gluetun endpoint can be re-pointed; WARP has no location setting")
        # A new server is a new exit IP and a few seconds without a tunnel, under every stream already on this
        # endpoint: the provider would see a playing stream jump address, which is what a stream's fixed route exists
        # to prevent. So it waits until nothing is playing through it.
        hub = self.app.hub
        # The submitted row may carry an edited, unsaved SOCKS address; the container being re-pointed is the one
        # the saved row names, so streams on either address count.
        stored = next((e for e in ((self.app.store.get().get("egress") or {}).get("endpoints") or [])
                       if isinstance(e, dict) and e.get("id") == endpoint.get("id")), {})
        addresses = {a for a in (endpoint.get("socks"), stored.get("socks")) if a}
        playing = sum(hub.streams_on_route(a, egress=(self.app.store.get().get("egress") or {}))
                      for a in addresses) if hub is not None else 0
        # A loopback SOCKS address is a Gluetun coax shares a network with (docker-compose.vpn.yml): there every
        # stream, "direct" ones included, already leaves through that tunnel, so all of them would be moved.
        if hub is not None and any(egressmod._is_loopback_socks(a) for a in addresses):
            playing = max(playing, hub.streams_on_route(None, everything=True))
        if playing:
            raise bad_request("%d stream(s) or on demand play(s) are going through this endpoint; changing its "
                              "location would move their exit address. Apply it when they have stopped." % playing)
        endpoint = configmod.unmasked_endpoint(endpoint, self.app.store.get())
        try:
            applied = egressmod.apply_location(endpoint)
            return {"ok": True, "result": applied,
                    "confirmed": egressmod.probe_control(endpoint)}
        except egressmod.PathError as exc:
            raise bad_request(str(exc))

    def h_egress_get(self):
        """The endpoints, the stored scores and the current pick per provider, for the Settings page."""
        from app import egress as egressmod

        cfg = self.app.store.get()
        settings = egressmod.default_settings()
        settings.update(cfg.get("egress") or {})
        # Masked like `/api/config` does it. An endpoint's `api_key` is a Gluetun control-server credential and
        # `license_key` is a WARP+ key, and this response is read by a browser page, so it carries the same shape
        # rather than the stored secrets.
        settings["endpoints"] = [configmod.mask_endpoint(e) for e in settings.get("endpoints") or []]
        providers = [{"id": p.get("id"), "name": p.get("name")} for p in cfg.get("providers") or []]
        kinds = {p.get("id"): p.get("type") for p in cfg.get("providers") or []}
        chosen = {p["id"]: egressmod.endpoint_for(settings, p["id"], kind=kinds.get(p["id"]))[0] for p in providers}
        return {"ok": True, "egress": settings, "providers": providers, "chosen": chosen,
                "weights": egressmod.WEIGHTS, "kinds": list(egressmod.KINDS)}

    def h_status_stop(self):
        """The Status page's Stop button: end a live channel's session, or one viewer's play of an on demand title
        (and the Plex conversion reading it), now. The provider line is released."""
        body = self._body_object()
        what = body.get("type")
        if what == "channel":
            hub = self.app.hub
            if hub is None:
                raise bad_request("nothing is playing")
            # hub.stop matches the id as text: a live channel's number, or a browser watch's own id ("w1").
            cid, inst = body.get("channel_id"), body.get("instance") or 0
            if isinstance(cid, bool) or not isinstance(cid, (int, str)) or not str(cid).strip():
                raise bad_request("channel_id is required")
            cid = str(cid).strip()
            if isinstance(inst, bool) or not str(inst).strip().isascii() \
                    or not str(inst).strip().isdecimal() or len(str(inst).strip()) > 9:
                raise bad_request("instance must be a number")
            try:
                name = hub.stop(cid, int(inst))
            except LookupError as exc:
                raise bad_request(str(exc))
            return {"ok": True, "text": "%s stopped." % self._named({"channel_id": cid, "channel": name})["channel"]}
        if what == "vod":
            plays = self.app.vod_plays
            ip, pid = str(body.get("client_ip") or ""), str(body.get("provider_id") or "")
            kind, item = str(body.get("kind") or ""), str(body.get("item_id") or "")
            if plays is None or not (ip and pid and kind and item):
                raise bad_request("nothing to stop")
            # A Plex conversion reads the title from coax itself: end this viewer's first, or its ffmpeg reconnects.
            plex = self.app.plex
            stopped = 0
            if plex is not None and getattr(plex, "transcoder", None) is not None:
                stopped += plex.transcoder.stop_reading(
                    "/vod/%s/%s/%s." % (pid, "e" if kind in ("e", "episode") else "m", item), ip)
            stopped += plays.stop_title(ip, pid, kind, item)
            return {"ok": True, "text": "Stopped."} if stopped else {"ok": False, "text": "Nothing was playing."}
        raise bad_request("type must be channel or vod")

    # -- Channels DVR monitor (app.dvrmon): what the DVR plays and records, its viewing history
    def _dvrmon(self, method, *args):
        mon = self.app.dvrmon
        if mon is None:
            raise ApiError(503, "the Channels DVR monitor is not running")
        try:
            return getattr(mon, method)(*args)
        except lazy("app.dvrmon").MonitorError as exc:
            raise ApiError(exc.status, str(exc))

    def h_dvrmon_get(self):
        """The Status page's Channels DVR section. Asking keeps the device and guide reads on for a while."""
        self._dvrmon("touch")
        snap = self._dvrmon("snapshot")
        if snap and snap.get("now_playing"):
            snap["now_playing"] = self._viewer_plays(snap["now_playing"])
        # Which plays are coax channels: Status shows those on the channel's own card.
        for p in (snap or {}).get("now_playing") or []:
            cid = viewers.channel_of(p.get("device_id"), p.get("channel")) if p.get("kind") == "live" else None
            if cid is not None:
                p["coax_id"] = cid
        return self._named(snap)

    def _viewer_plays(self, plays):
        """Without coax's and the DVR's own connections to the DVR's stream address: nobody watches those."""
        match = lazy("app.dvrmon").KEY_STREAM.match
        direct = [(p, m) for p in plays if str(p.get("key")).startswith("6-stream-") and (m := match(p["key"]))]
        if not direct:
            return plays
        cfg = self.app.store.get()
        tuner = lazy("app.hdhr")
        set_to = tuner.dvr_addresses(cfg) or set()
        dvr = set_to | {"127.0.0.1"}   # the added loopback is never taken for the way coax reaches the DVR
        host = urllib.parse.urlsplit(((cfg.get("server") or {}).get("base_url") or "").strip()).hostname
        coax = {address_toward(ip) for ip in set_to} | (tuner._addresses(host) if host else set())
        dvrs = {str(p.get("id")) for p in cfg.get("providers") or [] if p.get("type") == "dvrhdhr"}
        hub = self.app.hub
        drop = [p for p, m in direct if m[3] in dvr or m[3] in coax]
        # While coax plays a tuner channel through the DVR, exactly one of that channel's connections is its own:
        # its own address, else Docker's gateway, else one shared with the DVR, else any, so the count stays right.
        gateways = tuner._gateways()
        for channel in {sid for pid, sid in (hub.playing() if hub is not None else []) if str(pid) in dvrs}:
            rows = [(p, m[3]) for p, m in direct if "%s/%s" % (m[1], m[2]) == channel]
            if rows:
                pick = min(rows, key=lambda row: 0 if row[1] in coax - dvr else 1 if row[1] in gateways - coax - dvr
                           else 2 if row[1] in coax else 4 if row[1] in dvr else 3)
                if pick[1] not in dvr or pick[1] in coax:
                    drop.append(pick[0])
        return [p for p in plays if p not in drop]

    def _dvr_plays_itself(self, cfg, session):
        """True for a session of a channel Channels DVR plays from its own tuner: its plays of that channel are not
        behind this session, unless the DVR is the session's client."""
        channel = lazy("app.hub").channel_of(cfg, id=session.get("channel_id"))    # game channels are not in config
        if not channel or not lazy("app.guide.output").direct_url(cfg, channel):
            return False
        return not any(lazy("app.hdhr")._from_dvr(cfg, c.get("ip")) for c in session.get("clients") or [])

    def h_dvrmon_stop(self):
        """Stop a session's playback on its Channels app. The browser names the session; coax knows its address."""
        key = self._body_object().get("key")
        if not isinstance(key, str) or not key.strip() or len(key) > 200:
            raise bad_request("key is required")
        self._dvrmon("stop_playback", key)
        return {"ok": True}

    def h_dvrmon_job(self, op):
        job_id = self._body_object().get("id")
        if not isinstance(job_id, str):
            raise bad_request("id is required")
        self._dvrmon("job_action", job_id, op)
        return {"ok": True}

    def h_dvrmon_history(self):
        try:
            days, offset, limit = (int(self.query.get(k) or d) for k, d in (("days", 7), ("offset", 0), ("limit", 50)))
        except ValueError:
            raise bad_request("days, offset and limit must be numbers")
        # A search is of what is shown: it never tells what a hidden login is.
        shown = str if self.is_admin else lazy("app.guide").Logins(self.app.store.get()).text
        return self._named(self._dvrmon("history", days, self.query.get("device") or "", self.query.get("q") or "",
                                        max(0, offset), max(1, min(limit, 500)), shown))

    def h_dvrmon_art(self, kind, ident):
        """An image the monitor names (a channel logo, a program's or job's artwork, a recording preview), looked up
        from the monitor's own reads and fetched by coax: a URL from the browser is never fetched."""
        valid = {"logo": ART_CHANNEL, "airing": ART_CHANNEL, "file": re.compile(r"^\d{1,12}$"),
                 "job": lazy("app.dvrmon").JOB_ID}[kind]
        src = self._dvrmon("art_source", kind, ident) if valid.match(ident) else None
        if src and src.startswith("/") and not src.startswith("//"):
            try:
                src = lazy("app.channels_dvr").dvr_url(self.app.store.get()) + src
            except Exception:  # noqa: BLE001 - the Channels DVR URL was cleared
                src = None
        if not src or urllib.parse.urlsplit(src).scheme not in ("http", "https"):
            raise not_found("no such image")
        ctype, body = self._dvr_art_fetch(src)
        self._send_bytes(200, body, ctype, {"Cache-Control": "private, max-age=%d" % ART_TTL,
                                            "X-Content-Type-Options": "nosniff"})

    def h_logo(self):
        """A channel's logo from coax's own copy (app.logos). Open: an app's image loader sends no sign-in, and the
        address has to be one coax knows as a logo before anything is fetched."""
        logos = lazy("app.logos")
        found = logos.get(self.app.store.get(), self.query.get("u") or "", rewind=self.query.get("b") == "rewind")
        if not found:
            # One coax cannot keep (an SVG, a host that refuses coax) is still the channel's: the player loads it itself.
            if not logos.known(self.app.store.get(), self.query.get("u") or ""):
                raise not_found("no such image")
            return self._send_bytes(302, b"", "text/plain", {"Location": self.query["u"], "Cache-Control": "max-age=%d" % logos.RETRY})
        self._send_bytes(200, found[1], found[0], {"Cache-Control": "public, max-age=%d" % found[2], "X-Content-Type-Options": "nosniff"})

    # -- Channels DVR admin reads (app.dvradmin): stateless reads over channels_dvr._call, no generic proxy
    def _dvradm(self, method, *args, **kw):
        fn = getattr(lazy("app.dvradmin"), method, None)
        if fn is None:
            raise ApiError(503, "%s is not available" % method)
        try:
            cfg = self.app.store.get()
            expected = self.query.get("dvr")
            if expected is not None and expected.strip().rstrip("/") != str(
                    (cfg.get("channels_dvr") or {}).get("url") or "").strip().rstrip("/"):
                raise ApiError(409, "The Channels DVR address changed. Reload Settings before trying again.")
            return fn(cfg, *args, **kw)
        except lazy("app.channels_dvr").DvrError as exc:
            raise ApiError(exc.status, exc.message)

    def h_dvradm_backups(self):
        return self._dvradm("backups_list")

    def h_dvradm_clients(self):
        return self._dvradm("clients_list")

    def h_dvradm_client_settings(self, cid):
        # One path segment (the route forbids a literal slash); a dot segment is not a client.
        # The segment arrives percent-encoded (api.js enc()s it): decode once here —
        # app.dvradmin quotes it again for upstream, so passing it raw double-encodes.
        cid = urllib.parse.unquote(cid)
        if cid in (".", ".."):
            raise not_found("unknown Channels DVR client %s" % (cid,))
        return self._dvradm("client_settings", cid)

    def _dvradm_rows(self, method):
        """A raw read of Channels DVR's files: a recording of a stream without a name is named by its URL."""
        rows = self._dvradm(method)
        if rows is None:   # Channels DVR's null for an empty list; a handler's None sends no answer
            return []
        return rows if self.is_admin else hide_texts(lazy("app.guide").Logins(self.app.store.get()), rows)

    def h_dvradm_trash(self):
        return self._dvradm_rows("trash_list")

    def h_dvradm_missing(self):
        return self._dvradm_rows("missing_content")

    def h_dvradm_frames(self):
        return self._dvradm_rows("frames_status")

    # DVR admin writes (maintenance + client settings). Before release, the maintainer
    # checks each action in Settings > Outputs (admins only) on a test DVR. None was run against
    # a real DVR when they were built. DELETE /dvr/guide is excluded by design: the maintenance
    # route rejects any action outside dvradmin.MAINTENANCE before dispatching.
    def h_dvradm_maintenance(self, action):
        if action not in lazy("app.dvradmin").MAINTENANCE:
            raise bad_request("unknown maintenance action %s" % (action,))
        body = self._body_object()
        # prune-deleted returns its reconcile dict directly; every other action returns
        # {"ok", "action", "result"} — either way the core's dict goes out as-is. Only a
        # literal JSON true confirms: "false" (or any other truthy value) must not.
        return self._dvradm("maintenance", action, body.get("confirm") is True, body.get("ids"))

    def h_dvradm_client_op(self, op):
        """One client-write op per route segment, dispatching on body fields (the /api/dvr/jobs/<op> style).
        copy takes {src, dst} (no cid); setting requires "key" and "value" present — an explicit null
        value passes through as None (DELETE/inherit downstream), an absent value is a 400."""
        body = self._body_object()
        if op == "rename":
            return self._dvradm("rename_client", body.get("cid"), body.get("alias"))
        if op == "remove":
            return self._dvradm("remove_client", body.get("cid"), body.get("confirm") is True)
        if op == "setting":
            if "key" not in body or "value" not in body:
                raise bad_request("setting needs both key and value (value may be null to restore the default)")
            return self._dvradm("set_client_setting", body.get("cid"), body.get("key"), body.get("value"))
        if op == "copy":
            return self._dvradm("copy_settings", body.get("src"), body.get("dst"))
        if op == "reset":
            return self._dvradm("reset_settings", body.get("cid"))
        if op == "sidebar":
            return self._dvradm("set_sidebar", body.get("cid"), body.get("items"))
        if op == "channelcollections":
            return self._dvradm("set_channelcollections", body.get("cid"), body.get("slugs"))
        raise not_found("unknown client operation %s" % (op,))

    # Backup writes (Task 4). Restore/delete/upload need confirm — enforced in app.dvradmin
    # as well as here: only a JSON true is forwarded as True. A restore returns its
    # {"ok", "state", "path"} dict with 200 even when still-down (the bounce may yet finish).
    def h_dvradm_backup_create(self):
        self._dvradm("backup_create")
        return {"ok": True}

    def h_dvradm_backup_delete(self):
        body = self._body_object()
        self._dvradm("backup_delete", body.get("name"), body.get("confirm") is True)
        return {"ok": True}

    def h_dvradm_backup_restore(self):
        body = self._body_object()
        return self._dvradm("backup_restore", body.get("name"), body.get("confirm") is True)

    def h_dvradm_backup_download(self):
        """Stream one backup zip from the DVR to the browser: the DVR's headers first, then
        chunks straight to the socket — the body is never buffered whole (unlike
        _dvr_art_fetch, which holds the full image under ART_MAX). A non-200 from the DVR is
        a 502 JSON error before any byte, so no error page is saved as a zip. The upstream
        request asks for ``Accept-Encoding: identity`` and the DVR's Content-Length is
        forwarded only when no decoding happened (no Content-Encoding on the answer):
        requests streams decoded bytes, under a stale compressed length the browser would
        hang or truncate. Framing is explicit — the promised Content-Length, or chunked
        when the DVR sends none — and an upstream break mid-stream closes the connection
        without completing the frame, so a truncated download reads as incomplete to the
        client instead of as a short, complete zip. A HEAD (_dispatch maps it onto this GET route) confirms existence
        with a cheap upstream HEAD — never a body fetch — mirrors the GET's 502 for a
        missing backup, and forwards the length when the DVR sends one. Returns None: the
        answer is already on the wire."""
        self._stream_socket()
        # The bound-DVR check lives in backup_download_request against the same cfg
        # snapshot this lookup reads (see dvradmin): one read, no validation/lookup race.
        url, filename = self._dvradm("backup_download_request", self.query.get("name"),
                                     *([self.query.get("dvr")] if self.query.get("dvr") else []))
        # RFC 5987: the fallback filename is header-safe (non-latin-1/control
        # chars become _, \ and " escaped), the real name rides pct-encoded in
        # filename* — a non-latin-1 name must not blow up send_header.
        raw_name = str(filename)
        safe_name = "".join(ch if 32 <= ord(ch) < 256 and ord(ch) != 127 else "_"
                            for ch in raw_name)
        disposition = ("attachment; filename=\"%s\"; filename*=UTF-8''%s"
                       % (safe_name.replace("\\", "\\\\").replace("\"", "\\\""),
                          urllib.parse.quote(raw_name, safe="!#$&+-.^_`|~")))
        import requests
        if self.command == "HEAD":
            try:
                resp = requests.head(url, headers={"Accept-Encoding": "identity"},
                                     timeout=(10, 120), allow_redirects=False)
            except requests.RequestException as exc:
                raise ApiError(502, "could not reach Channels DVR for the backup download: %s"
                               % str(exc)[:300])
            try:
                if resp.status_code != 200:
                    raise ApiError(502, "Channels DVR answered %s for the backup download"
                                   % resp.status_code)
                ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip() or "application/zip"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Disposition", disposition)
                self.send_header("Cache-Control", "no-store")
                length = resp.headers.get("Content-Length")
                if length and not resp.headers.get("Content-Encoding"):
                    self.send_header("Content-Length", length)
                self.end_headers()
            finally:
                resp.close()
            return
        try:
            resp = requests.get(url, stream=True, timeout=(10, 120), allow_redirects=False,
                                headers={"Accept-Encoding": "identity"})
        except requests.RequestException as exc:
            raise ApiError(502, "could not reach Channels DVR for the backup download: %s"
                           % str(exc)[:300])
        try:
            if resp.status_code != 200:
                raise ApiError(502, "Channels DVR answered %s for the backup download"
                               % resp.status_code)
            ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip() or "application/zip"
            length = resp.headers.get("Content-Length")
            framed = bool(length and not resp.headers.get("Content-Encoding"))
            # Chunked needs an HTTP/1.1 client; an HTTP/1.0 client gets the old
            # close-delimited body (framing it cannot read would corrupt the zip).
            chunked = not framed and self.request_version == "HTTP/1.1"
            if chunked or framed:
                self.protocol_version = "HTTP/1.1"
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Disposition", disposition)
            self.send_header("Cache-Control", "no-store")
            if framed:
                self.send_header("Content-Length", length)
            elif chunked:
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.close_connection = True
            self.end_headers()
            complete = False
            try:
                for chunk in resp.iter_content(256 * 1024):
                    if not chunk:
                        continue
                    if chunked:
                        self.wfile.write(("%x\r\n" % len(chunk)).encode("ascii") + chunk + b"\r\n")
                    else:
                        self.wfile.write(chunk)
                    self.wfile.flush()
                complete = True
            except (BrokenPipeError, ConnectionResetError):
                log.debug("backup download: the client went away mid-stream")
            except requests.RequestException as exc:
                # The 200 headers are already on the wire, so no error response can
                # follow. Closing below without completing the frame (no final chunk,
                # or short of the promised length) is what tells the client the
                # download is incomplete, instead of a short body that looks whole.
                log.warning("backup download: the upstream stream broke mid-download: %s", exc)
            if complete and chunked:
                try:
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
            elif not complete:
                try:
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self.close_connection = True
        finally:
            resp.close()

    def h_dvradm_backup_upload(self):
        """Restore from an uploaded backup zip (multipart/form-data; the one route exempted
        from the JSON content-type gate in _refuse_cross_site). A Content-Length is required
        (chunked is unsupported) and capped at dvradmin.BACKUP_UPLOAD_MAX, read at call time;
        the confirm field must be the string "true" before anything upstream is called. The
        file part's spool is rewound and handed to dvradmin; every spool parse_multipart
        produced is closed here."""
        # Bind the restore to the DVR configured when the request started: the spool
        # read below can take a while, and a concurrent save to another DVR must not
        # retarget this upload (checked again in dvradmin against its cfg snapshot).
        dvr_at_start = str(((self.app.store.get().get("channels_dvr") or {}).get("url") or "")).strip().rstrip("/")
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            raise bad_request("a backup upload needs a Content-Length")
        try:
            content_length = int(raw_length)
        except ValueError:
            raise bad_request("invalid Content-Length")
        if content_length < 0:
            raise bad_request("invalid Content-Length")
        admin = lazy("app.dvradmin")
        if content_length > admin.BACKUP_UPLOAD_MAX:
            self.close_connection = True          # the body is left unread
            raise ApiError(413, "the backup file is too large")
        boundary = ""
        for param in (self.headers.get("Content-Type") or "").split(";")[1:]:
            key, sep, value = param.partition("=")
            if sep and key.strip().lower() == "boundary":
                boundary = value.strip().strip("\"")
        if not boundary:
            raise bad_request("a backup upload needs a multipart boundary")
        try:
            fields, parts = admin.parse_multipart(self.rfile, content_length, boundary)
        except lazy("app.channels_dvr").DvrError as exc:
            raise ApiError(exc.status, exc.message)
        try:
            if fields.get("confirm") != "true":
                raise bad_request("restoring a Channels DVR backup needs confirm=\"true\"")
            part = parts.get("file")
            if part is None:
                raise bad_request("a backup upload needs a file part named file")
            filename, spool = part
            spool.seek(0)
            return self._dvradm("backup_restore_upload", spool, filename, True, expected_dvr=dvr_at_start)
        finally:
            for _name, spool in parts.values():
                try:
                    spool.close()
                except Exception:                     # noqa: BLE001 - cleanup must not mask the answer
                    pass

    def _dvr_art_fetch(self, url):
        now, cache, lock = time.time(), self.app.dvr_art, self.app.dvr_art_lock
        with lock:
            hit = cache.get(url)
            if hit and hit[0] > now:
                return hit[1], hit[2]
        import requests
        body, end = b"", time.monotonic() + 15    # the whole image: the 5 s only bounds one read
        try:
            with requests.get(url, timeout=5, stream=True, allow_redirects=False) as resp:
                ctype = (resp.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if resp.status_code != 200 or ctype not in ART_TYPES:
                    raise not_found("no such image")
                for chunk in resp.iter_content(65536):
                    body += chunk
                    if len(body) > ART_MAX:
                        raise ApiError(502, "the image is too large")
                    if time.monotonic() > end:
                        raise ApiError(502, "could not fetch the image")
        except requests.RequestException:
            raise ApiError(502, "could not fetch the image")
        with lock:
            for old in [k for k, v in cache.items() if v[0] <= now]:
                del cache[old]
            cache[url] = (now + ART_TTL, ctype, body)
            while sum(len(v[2]) for v in cache.values()) > ART_CACHE_BYTES:
                cache.popitem(last=False)
        return ctype, body

    def h_channel_unblock(self, channel_id):
        """Lift Smart Standby's block on one stream of a channel now."""
        body = self._body_object()
        hub = self.app.hub
        if hub is None or not hasattr(hub, "unblock"):
            raise bad_request("feed health is not running")
        try:
            hub.unblock(int(channel_id), str(body.get("provider") or ""), str(body.get("stream_id") or ""))
        except LookupError as exc:
            raise bad_request(str(exc))
        return {"ok": True}

    def h_channel_attach(self, channel_id):
        channel_id = int(channel_id)
        body = self._body_object()
        refs = stream_refs(body.get("streams"))
        mode = body.get("mode", "append")
        if mode not in ("append", "replace", "order"):
            raise bad_request("mode must be append, replace or order")

        def mutate(cfg):
            channel = find_channel(cfg, channel_id)
            # Resulting-state guards like the channel PUT: appending/reordering can split a
            # direct-HLS lineup into a source collision (or newly send the channel at a live
            # game's number). Refused here, under the lock, so the stored streams stay put.
            lineup_ids = {l["id"] for l in cfg["lineups"] if channel_id in l["channels"]}
            orig_clashes, orig_sent, before_games = _sent_baseline(cfg, channel_id, lineup_ids, want_sent=True)
            had_enabled = any(not r.get("disabled") for r in channel["streams"])
            if mode == "order":
                # Reorder the channel's current streams (Status card drag): flags stay as saved, streams not
                # in the list keep their order after it, and refs no longer on the channel are ignored.
                key = lazy("app.providers.tuners").keyer(cfg)    # a tuner channel saved twice moves as one
                rank = {key(r): i for i, r in enumerate(refs)}
                channel["streams"] = sorted(channel["streams"], key=lambda r: rank.get(key(r), len(rank)))
            else:
                if mode == "replace":
                    channel["streams"] = []
                have = {(r["provider"], r["stream_id"]) for r in channel["streams"]}
                for ref in refs:
                    if (ref["provider"], ref["stream_id"]) not in have:
                        channel["streams"].append(ref)
                        have.add((ref["provider"], ref["stream_id"]))
            if had_enabled and not any(not r.get("disabled") for r in channel["streams"]):
                raise ApiError(400, "keep at least one stream of the channel enabled",
                               {"code": "keep_one_enabled"})
            refusal = _resulting_state_refusal(cfg, channel, orig_clashes,
                                               lambda lid: lid not in orig_sent,
                                               before_games=before_games)
            if refusal:
                kind, detail, lineup = refusal
                if kind == "clash":
                    raise bad_request("this save would make lineup %s share Channels DVR source %s with "
                                      "lineup %s; delete one lineup and recreate it under another id"
                                      % (lineup["id"], detail[0], detail[1]))
                raise bad_request("number %s is held by a live game channel in lineup %s"
                                  % (format_number(detail[0]), lineup["id"]))
            return channel
        channel = self.app.store.update(mutate)
        cfg = self.app.store.get()
        return self._channel_view(channel, cfg, self._lineup_map(cfg))

    def h_guide_zap2it(self):
        """Settings > Guide's zap2it card: what each lineup has stored."""
        return lazy("app.guide.zap2it").status(self.app.store.get())

    def h_guide_zap2it_providers(self):
        """The one GET here that asks another site: the lineups of the postal code the user typed."""
        zap2it = lazy("app.guide.zap2it")
        try:
            return {"providers": zap2it.providers(self.query.get("country", ""), self.query.get("postal", ""))}
        except ValueError as e:      # the postal code
            raise bad_request(str(e))
        except zap2it.Zap2itError as e:
            raise ApiError(502, str(e))

    # ------------------------------------------------------------ the Guide page
    # The GET routes read the config, the cached catalogs and the guide indexes: no request is made, nothing changes.
    def h_guide(self):
        return self.app.browser.info(self._guide_keep())

    def h_guide_sources(self):
        return lazy("app.guide.sources").summary(self._shared_config(self.app.store.get()))

    def h_sports(self):
        """The Sports page's tree: sport, country, league or cup, with the index's refresh status."""
        index = lazy("app.sports.index")
        return {"status": index.status(), "sports": index.tree()}

    def _sports_plan(self, cfg, now):
        """The followed games, their game channel plan and the counter."""
        index, sguide = lazy("app.sports.index"), lazy("app.sports.guide")
        channels = lazy("app.sports.channels")
        # the stored numbers first, planned from the same games as the pool (stored ones the index dropped too)
        games = channels.with_stored(index.followed(*sguide.follows(cfg), sguide.picks(cfg)))
        plan = sguide.plan(games, cfg, now, held=channels.held())
        counter = sguide.counter(games, plan, now, cfg)
        # Every lineup switched on sends Gracenote stations only (or Channels DVR HLS): none can list a game
        # channel, and "Channel 6003" on the page would be a channel nobody has. The page says so.
        lineups = [l for l in cfg.get("lineups") or [] if l.get("enabled", True) is not False]
        if lineups and not any(lazy("app.guide.output").carries_games(l) for l in lineups):
            counter["unlisted"] = True
        return plan, counter

    @staticmethod
    def _sports_games(games, plan, follows, picked):
        record = lazy("app.sports.record")
        held, first = record.requests(), lazy("app.sports.channels").first_streams()
        return [dict(sports_game(g, follows, picked, first.get(g["key"])), guide=plan.get(g["key"]), record=record.public(held.get(g["key"])))
                for g in games]

    def h_sports_league(self):
        found = lazy("app.sports.index").league(self.query.get("key") or "")
        if found is None:
            raise not_found("unknown league")
        cfg = self.app.store.get()
        plan = self._sports_plan(cfg, time.time())[0]
        follows = lazy("app.sports.guide").follows(cfg)
        favs = self._sports_favorites(cfg)
        for t in found["teams"]:
            t["in_guide"], t["pinned"] = t["key"] in follows[1], t["key"] in favs[1]
        picked = lazy("app.sports.guide").sessions(cfg)
        # a motorsport league's picked sessions, as the Browse tree gives them (None when not in the guide)
        sessions = {"sessions": picked.get(found["league"]["key"])} if found["league"].get("sport") == "Motorsport" else {}
        return {**found, **sessions, "in_guide": found["league"]["key"] in follows[0],
                "pinned": found["league"]["key"] in favs[0],
                "games": self._named(self._sports_games(found["games"], plan, follows, picked))}

    def h_sports_team(self):
        found = lazy("app.sports.index").team(self.query.get("key") or "")
        if found is None:
            raise not_found("unknown team")
        cfg = self.app.store.get()
        plan = self._sports_plan(cfg, time.time())[0]
        follows = lazy("app.sports.guide").follows(cfg)
        return {**found, "in_guide": found["team"]["key"] in follows[1],
                "pinned": found["team"]["key"] in self._sports_favorites(cfg)[1],
                "games": self._named(self._sports_games(found["games"], plan, follows, lazy("app.sports.guide").sessions(cfg)))}

    @staticmethod
    def _sports_favorites(cfg):
        """(league keys, team keys) pinned on the page, with the key each became (index.canonical), as follows."""
        return lazy("app.sports.guide").follows({"sports": {"guide": cfg["sports"]["favorites"]}})

    def _sports_offseason(self):
        """offseason=1: leagues and sports with no games in the index's 14 days are listed too."""
        return self.query.get("offseason") == "1"

    def h_sports_search(self):
        """Leagues and teams by name or country (index.search), through the page's filter unless all=1 (the filter's
        own pickers, which must find what it hides)."""
        found = lazy("app.sports.index").search(self.query.get("q") or "", offseason=self._sports_offseason())
        cfg = self.app.store.get()
        if self.query.get("all") != "1":
            f = lazy("app.sports.pagefilter").Filter(cfg)
            found["leagues"] = [x for x in found["leagues"] if f.league(x["sport"], x["country"], x["key"])]
            found["teams"] = [x for x in found["teams"] if f.team(x["sport"], x["country"], x["key"])]
        follows, favs = lazy("app.sports.guide").follows(cfg), self._sports_favorites(cfg)
        for i, kind in enumerate(("leagues", "teams")):
            for row in found[kind]:
                row["in_guide"], row["pinned"] = row["key"] in follows[i], row["key"] in favs[i]
        return found

    def _sports_sport(self, cfg, counts, window, sport):
        """The sport asked for (400 when not a sport label), else the first pinned with games in the 14 days (window:
        the sports with any), else the first with games (counts), else the first with any."""
        taxonomy = lazy("app.sports.taxonomy")
        if sport:
            if sport not in taxonomy.SPORTS:
                raise bad_request("unknown sport %s" % sport)
            return sport
        return next((s for s in cfg["sports"]["pinned"] if s in window), None) or next(
            (s for s in taxonomy.SPORTS if counts.get(s)), None) or next(
            (s for s in taxonomy.SPORTS if s in window), taxonomy.SPORTS[0])

    def h_sports_day(self):
        """One day of one sport or all visible pins (sport=pinned) (days in coax's time zone): its games by league (pinned leagues first), the games of
        each pinned club that day ("clubs"), the next 14 days' counts, each
        sport's count that day, the game channel counter and the index's refresh status. The sports listed are the
        pinned ones with games in the 14 days, then the others with games that day; every sport with offseason=1.
        Everything goes through the page's filter (sports.filter, app.sports.pagefilter)."""
        index, taxonomy = lazy("app.sports.index"), lazy("app.sports.taxonomy")
        cfg, now = self.app.store.get(), time.time()
        zone = zoneinfo.ZoneInfo(lazy("app.tz").effective(cfg)[0])
        today = datetime.datetime.fromtimestamp(now, zone).date()
        text = (self.query.get("date") or "").strip()
        try:
            date = datetime.date.fromisoformat(text) if text else today
        except ValueError:
            raise bad_request("date must be YYYY-MM-DD")

        def bounds(day):
            first = datetime.datetime.combine(day, datetime.time(), zone)
            return int(first.timestamp()), int((first + datetime.timedelta(days=1)).timestamp())

        dates = [today + datetime.timedelta(days=i) for i in range(index.DAYS)]
        lo, hi = bounds(date)
        by_sport, by_day = {}, {}
        f = lazy("app.sports.pagefilter").Filter(cfg)
        for sport, country, lk, start, tks in index.listing():
            if not f.game(sport, country, lk, tks):
                continue
            if lo <= start < hi:
                by_sport[sport] = by_sport.get(sport, 0) + 1
            by_day[(sport, datetime.datetime.fromtimestamp(start, zone).date())] = by_day.get(
                (sport, datetime.datetime.fromtimestamp(start, zone).date()), 0) + 1
        window = {s for s, _ in by_day}
        pinned, every = cfg["sports"]["pinned"], self._sports_offseason()
        sports = [{"sport": s, "pinned": s in pinned, "games": by_sport.get(s, 0)}
                  for s in [s for s in pinned if every or s in window]
                  + [s for s in taxonomy.SPORTS if s not in pinned and (every or by_sport.get(s))]
                  if f.ok("sports", s)]
        sport = (self.query.get("sport") or "").strip()
        selected = [s["sport"] for s in sports if s["pinned"]] if sport == "pinned" else []
        if not selected:
            sport = self._sports_sport(cfg, by_sport, window, "" if sport == "pinned" else sport)
            selected = [sport]
        plan, counter = self._sports_plan(cfg, now)
        follows, picked = lazy("app.sports.guide").follows(cfg), lazy("app.sports.guide").sessions(cfg)
        followed, (fav_leagues, fav_teams) = follows[0], self._sports_favorites(cfg)
        games = index.starting(lo, hi, *selected)
        info = index.leagues_of({g["league_key"] for g in games})
        games = [g for g in games if f.game(g["sport"], (info.get(g["league_key"]) or {}).get("country", ""),
                                            g["league_key"], [t["key"] for t in g["teams"]])]
        record = lazy("app.sports.record")
        held, first = record.requests(now), lazy("app.sports.channels").first_streams()
        leagues, clubs = {}, {}
        # a pinned club by its own country: one of a hidden country stays hidden, also when it plays abroad
        fav_teams = {k for k, t in index.teams_of(fav_teams).items() if f.team(t["sport"], t["country"], k)}
        for g in games:
            lg = info.get(g["league_key"]) or {"key": g["league_key"], "name": g["league"]["name"], "country": "",
                                                "kind": "league", "logo": ""}
            row = leagues.setdefault(g["league_key"], {k: lg[k] for k in ("key", "name", "country", "kind", "logo")}
                                     | {"in_guide": g["league_key"] in followed,
                                        "pinned": g["league_key"] in fav_leagues, "games": []}
                                     # a motorsport league's session filter: what is picked, None when not in the guide
                                     | ({"sessions": picked.get(g["league_key"])} if g["sport"] == "Motorsport" else {}))
            if sport == "pinned":
                row["sport"] = g["sport"]
            shown = dict(sports_game(g, follows, picked, first.get(g["key"])), guide=plan.get(g["key"]),
                         record=record.public(held.get(g["key"])))
            row["games"].append(shown)
            for t in g["teams"]:
                if t["key"] in fav_teams:
                    clubs.setdefault(t["key"], {"key": t["key"], "name": t["name"], "logo": t["logo"], "pinned": True,
                                                "in_guide": t["key"] in follows[1], "games": []})["games"].append(shown)
        return {"date": date.isoformat(), "sport": sport,
                "days": [{"date": d.isoformat(), "games": sum(by_day.get((s, d), 0) for s in selected)} for d in dates],
                "leagues": self._named(sorted(leagues.values(), key=lambda x: (not x["pinned"], not x["in_guide"],
                                                                               x["games"][0]["start"]))),
                "clubs": self._named(sorted(clubs.values(), key=lambda x: x["name"].lower())),
                "sports": sports, "counter": counter, "status": index.status(), "filters": f.active()}

    def h_sports_browse(self):
        """One sport's countries, leagues and teams over the index's 14 days, with what is in the guide (and each
        motorsport league's "sessions": those picked, None when not in the guide)."""
        index = lazy("app.sports.index")
        cfg = self.app.store.get()
        counts, f = {}, lazy("app.sports.pagefilter").Filter(cfg)
        for s, country, lk, _, tks in index.listing():
            if f.game(s, country, lk, tks):
                counts[s] = counts.get(s, 0) + 1
        sport = self._sports_sport(cfg, counts, set(counts), (self.query.get("sport") or "").strip())
        leagues, teams = lazy("app.sports.guide").follows(cfg)
        picked = lazy("app.sports.guide").sessions(cfg)
        countries = []
        for c in index.browse(sport, self._sports_offseason()):      # through the page's filter
            country = "" if c["country"] == "International" else c["country"]
            kept = []
            for lg in c["leagues"]:
                if f.league(sport, country, lg["key"]):
                    # a club by its own country too: a club of a hidden country is hidden in an international cup
                    lg["teams"] = [t for t in lg["teams"] if f.team(sport, t["country"], t["key"])]
                    if lg["teams"] or not f.only_teams():
                        kept.append(lg)
            if kept:
                countries.append(dict(c, leagues=kept))
        fav_leagues, fav_teams = self._sports_favorites(cfg)
        for c in countries:
            for lg in c["leagues"]:
                lg["in_guide"], lg["pinned"] = lg["key"] in leagues, lg["key"] in fav_leagues
                if sport == "Motorsport":
                    lg["sessions"] = picked.get(lg["key"])
                for t in lg["teams"]:
                    t["in_guide"], t["pinned"] = t["key"] in teams, t["key"] in fav_teams
        return {"sport": sport, "countries": countries}

    def h_sports_filter(self):
        """The page's filter as saved, with what it can pick: every sport, region and country (with its region), and
        the names of the leagues and teams picked."""
        index, regions = lazy("app.sports.index"), lazy("app.sports.regions")
        cfg = self.app.store.get()
        f = cfg["sports"]["filter"]
        moved = [index.canonical(kind, f[kind + "s"]["items"]) for kind in ("league", "team")]
        names = {**index.leagues_of(set(f["leagues"]["items"]) | set(moved[0].values())),
                 **index.teams_of(set(f["teams"]["items"]) | set(moved[1].values()))}
        # an item saved under a key that became another's is named as that one is now
        names.update({old: names[new] for old, new in {**moved[0], **moved[1]}.items() if new in names})
        return {"filter": f, "names": names, "sports": list(lazy("app.sports.taxonomy").SPORTS),
                "regions": list(regions.REGIONS),
                "countries": [{"country": c, "region": regions.region(c)} for c in index.countries()]}

    def h_sports_filter_save(self):
        """Change one dimension of the page's filter on the server's current state: {dimension, mode: all|only|never}
        sets its mode and keeps its items; {dimension, item, on} adds or removes one item."""
        body = self._body_object()
        dim, mode, item, on = body.get("dimension"), body.get("mode"), body.get("item"), body.get("on")
        configmod = lazy("app.config")
        if dim not in configmod.SPORTS_FILTER:
            raise bad_request("dimension must be one of %s" % ", ".join(configmod.SPORTS_FILTER))
        if mode is not None and mode not in configmod.SPORTS_FILTER_MODES:
            raise bad_request("mode must be all, only or never")
        if item is not None and (not isinstance(item, str) or not item.strip() or not isinstance(on, bool)):
            raise bad_request("item must be a name or key, with on true or false")
        if mode is None and item is None:
            raise bad_request("mode or item is required")

        def mutate(cfg):
            d = dict(cfg["sports"]["filter"][dim])
            if mode is not None:
                d["mode"] = mode
            if item is not None:
                d["items"] = [i for i in d["items"] if i != item.strip()] + ([item.strip()] if on else [])
            cfg["sports"]["filter"] = dict(cfg["sports"]["filter"], **{dim: d})
        self.app.store.update(mutate)
        return {"filter": self.app.store.get()["sports"]["filter"]}

    def h_sports_limit(self):
        """Save the daily game-channel cap (sports.game_limit): {limit: 1..300}; answers {limit, counter}."""
        configmod = lazy("app.config")
        body = self._body_object()
        limit = body.get("limit")
        if isinstance(limit, bool) or not isinstance(limit, int) or \
                not (configmod.SPORTS_GAME_LIMIT_MIN <= limit <= configmod.SPORTS_GAME_LIMIT_MAX):
            raise bad_request("limit must be a whole number from %d to %d" % (
                configmod.SPORTS_GAME_LIMIT_MIN, configmod.SPORTS_GAME_LIMIT_MAX))
        self.app.store.update(lambda cfg: cfg["sports"].__setitem__("game_limit", limit))
        cfg, now = self.app.store.get(), time.time()
        lazy("app.sports.channels").plan(cfg, now, self.app.health)      # never raises
        return {"limit": limit, "counter": self._sports_plan(cfg, now)[1]}

    def h_sports_pin(self):
        """Pin a sport ({sport, pinned}: answers {pinned: sports}) or a league or team ({kind, key, pinned}: answers
        {favorites}); page only. A league or team is pinned only when the index knows it, and unpinned always, with
        any entry stored under a key that became this one."""
        body = self._body_object()
        sport, pinned, kind = body.get("sport"), body.get("pinned"), body.get("kind")
        if not isinstance(pinned, bool):
            raise bad_request("pinned must be true or false")
        if kind is not None:
            index, key = lazy("app.sports.index"), body.get("key")
            if kind not in ("league", "team"):
                raise bad_request("kind must be league or team")
            if not isinstance(key, str) or not key.strip():
                raise bad_request("key is required")
            key = key.strip()
            if pinned and not index.exists(kind, key):
                raise bad_request("unknown %s %s" % (kind, key))

            def pin(cfg):
                favs = cfg["sports"]["favorites"]
                moved = index.canonical(kind, [e["key"] for e in favs if e["kind"] == kind])
                favs = [e for e in favs if not (e["kind"] == kind and key in (e["key"], moved.get(e["key"])))]
                cfg["sports"]["favorites"] = favs + ([{"kind": kind, "key": key}] if pinned else [])
                return list(cfg["sports"]["favorites"])
            return {"favorites": self.app.store.update(pin)}
        if sport not in lazy("app.sports.taxonomy").SPORTS:
            raise bad_request("unknown sport %s" % sport)

        def mutate(cfg):
            pins = [p for p in cfg["sports"]["pinned"] if p != sport]
            cfg["sports"]["pinned"] = pins + [sport] if pinned else pins
            return list(cfg["sports"]["pinned"])
        return {"pinned": self.app.store.update(mutate)}

    def h_sports_guide(self):
        """Add a league or team to the guide, or take it out. Refused (409) when it would put more than the
        daily game-channel limit on one local day. "sessions" (a list out of practice, sprint, qualifying, race) with "on": true
        sets what a motorsport league is followed for, also on one already in the guide; without it a league keeps
        what it had."""
        index, sguide = lazy("app.sports.index"), lazy("app.sports.guide")
        body = self._body_object()
        kind, key, on = body.get("kind"), body.get("key"), body.get("on")
        if kind == "sport":
            raise bad_request("a whole sport cannot be added to the guide: add its leagues or teams")
        if kind not in ("league", "team"):
            raise bad_request("kind must be league or team")
        if not isinstance(key, str) or not key.strip():
            raise bad_request("key is required")
        if not isinstance(on, bool):
            raise bad_request("on must be true or false")
        key = key.strip()
        # an unknown key can always be taken out (a league with no games left drops out of the index)
        if on and not index.exists(kind, key):
            raise bad_request("unknown %s %s" % (kind, key))
        sessions = body.get("sessions")
        if sessions is not None and not isinstance(sessions, list):
            raise bad_request("sessions must be a list")
        # only a motorsport league has sessions: for anything else they are left out, not refused
        if kind != "league" or not on or (index.leagues_of([key]).get(key) or {}).get("sport") != "Motorsport":
            sessions = None
        now = time.time()

        def mutate(cfg):
            old = copy.deepcopy(cfg)
            entries = cfg["sports"]["guide"]
            was = next((e for e in entries if (e["kind"], e["key"]) == (kind, key)), None)
            if not on and kind in ("league", "team"):   # also the entries stored under a key that became this one
                moved = index.canonical(kind, [e["key"] for e in entries if e["kind"] == kind])
                entries = cfg["sports"]["guide"] = [e for e in entries if not (
                    e["kind"] == kind and moved.get(e["key"]) == key)]
            entry = {"kind": kind, "key": key}
            picked = (was or {}).get("sessions") if sessions is None else lazy("app.config").sports_sessions(sessions)
            if picked is not None:
                entry["sessions"] = picked
            if on and was:      # a change of sessions keeps the entry's place
                cfg["sports"]["guide"] = [entry if e is was else e for e in entries]
            else:
                cfg["sports"]["guide"] = [e for e in entries if e is not was] + ([entry] if on else [])
            if on:
                leagues, teams = sguide.follows(cfg)
                over = sguide.check(index.followed(leagues, teams, sguide.picks(cfg)), old, cfg, now)
                if over:
                    zone = zoneinfo.ZoneInfo(lazy("app.tz").effective(cfg)[0])
                    raise ApiError(409, sguide.message(over, zone, cfg),
                                   {"window": {"start": over[0], "stop": over[1]}, "count": over[2]})
        self.app.store.update(mutate)
        cfg = self.app.store.get()
        lazy("app.sports.channels").plan(cfg, now, self.app.health)    # never raises
        return {"guide": cfg["sports"]["guide"], "counter": self._sports_plan(cfg, now)[1]}

    def h_sports_record(self):
        """Record one game, or cancel it. on: a game that has not started is held until Channels DVR has the
        recording (app.sports.record) and gets its own guide entry (kind game), even when a follow covers it; refused
        (409) like any follow over the daily cap. off: the request goes, with the Channels DVR job coax made (502 when
        Channels DVR cannot be reached; the request stays) and the guide entry Record added."""
        index, sguide, record = lazy("app.sports.index"), lazy("app.sports.guide"), lazy("app.sports.record")
        body = self._body_object()
        key, on = body.get("key"), body.get("on")
        if not isinstance(key, str) or not key.strip():
            raise bad_request("key is required")
        if not isinstance(on, bool):
            raise bad_request("on must be true or false")
        key, now = key.strip(), time.time()
        key = index.renamed([key]).get(key, key)    # a page opened before a better source's copy took the game
        if on:
            game = next((g for g in index.followed((), (), [key]) if g["key"] == key), None)
            if game is None:
                raise bad_request("unknown game %s" % key)
            # an untimed game's start is 12:00 UTC of its date: it can be recorded until that day is over everywhere
            if (game["start"] if game.get("timed", True) else game["start"] + sguide.AHEAD) <= now:
                raise bad_request("the game has started: Record is for a game that has not")
            cfg = self.app.store.get()
            # The recording is made on the game's channel in a lineup Channels DVR has. With none that lists game
            # channels (a lineup sending only Gracenote stations cannot), the request stayed held until the game
            # was over and nothing was recorded, with no word of it.
            output = lazy("app.guide.output")
            if not any(l.get("dvr") and output.carries_games(l) for l in cfg.get("lineups") or []):
                raise ApiError(409, "No lineup in Channels DVR lists game channels, so nothing would be recorded. "
                                    "Game channels need a lineup added to Channels DVR that sends its own guide "
                                    "(not Gracenote stations only) with direct HLS off.")
            # always the game's own entry, even beside a league or team follow: taking that follow out later must not
            # take away the channel the recording is on
            added = not any((e["kind"], e["key"]) == ("game", key) for e in cfg["sports"]["guide"])

            def mutate(cfg):
                old = copy.deepcopy(cfg)
                cfg["sports"]["guide"].append({"kind": "game", "key": key})
                leagues, teams = sguide.follows(cfg)
                over = sguide.check(index.followed(leagues, teams, sguide.picks(cfg)), old, cfg, now)
                if over:
                    zone = zoneinfo.ZoneInfo(lazy("app.tz").effective(cfg)[0])
                    raise ApiError(409, sguide.message(over, zone, cfg),
                                   {"window": {"start": over[0], "stop": over[1]}, "count": over[2]})
            if added and key not in record.requests(now):
                self.app.store.update(mutate)
            try:
                request = record.hold(game, added)
            except OSError:
                if added:   # take back the guide entry just added: with no request, nothing would ever remove it
                    try:
                        record.unpick(self.app.store, [key])
                    except Exception:  # noqa: BLE001 - the answer below still says nothing was recorded
                        log.exception("could not take back the guide entry of %s", key)
                raise ApiError(500, "Could not keep the recording request on disk (see Logs); nothing was recorded")
            # Wake the DVR syncer even when the game was already followed (added=False, no config write above):
            # _record runs at the end of a sync pass, and without the wake a Record pressed minutes before
            # start waited for the next pass or tick, possibly past the airing. (Dec 2026 review)
            if self.app.dvr is not None:
                self.app.dvr.on_change(None, None)
        else:
            key = index.renamed([key]).get(key, key)    # a page can still hold the key from before its source moved
            request = record.requests(now).get(key)
            if request and request.get("job_id"):
                try:
                    lazy("app.channels_dvr").unschedule(self.app.store.get(), request["job_id"])
                except lazy("app.channels_dvr").DvrError as exc:
                    raise ApiError(502, "Could not cancel the recording in Channels DVR: %s" % exc.message)
            try:
                gone = record.drop(key)
            except OSError:
                raise ApiError(500, "Could not cancel the recording request on disk (see Logs); try again")
            if gone and gone.get("added"):
                record.unpick(self.app.store, [key])
            request = None
        cfg = self.app.store.get()
        lazy("app.sports.channels").plan(cfg, now, self.app.health)    # never raises
        return {"record": record.public(request), "counter": self._sports_plan(cfg, now)[1]}

    def h_guide_plex(self):
        """The Plex guide (Settings > Guide): whether it can work and which channels have a Plex station."""
        return lazy("app.guide.plexjob").status(self._shared_config(self.app.store.get()))

    def _guide_filters(self):
        q = self.query
        groups = []
        if q.get("groups"):
            try:
                groups = json.loads(q["groups"])
            except ValueError:
                groups = None
            if not isinstance(groups, list) or not all(isinstance(g, str) for g in groups):
                raise bad_request("groups must be a JSON list of group keys")
        browse = lazy("app.guide.browse")
        quality = q.get("quality") or ""
        if quality and quality not in browse.QUALITIES:
            raise bad_request("quality must be one of %s" % ", ".join(browse.QUALITIES))
        return browse.Filters(
            source=q.get("source") or "", collection=q.get("collection") or "", groups=frozenset(groups),
            quality=quality, keep=self._guide_keep(),
            **{key: q.get(key) in ("1", "true") for key in ("favorites", "all_groups")})

    def _guide_page(self):
        return (parse_int(self.query.get("offset"), "offset", 0, 0),
                parse_int(self.query.get("limit"), "limit", 50, 1, lazy("app.guide.browse").MAX_LIMIT))

    def h_guide_grid(self):
        q = self.query
        hours = parse_int(q.get("hours"), "hours", 3, 1, lazy("app.guide.browse").MAX_HOURS)
        offset, limit = self._guide_page()
        if q.get("start"):
            start = parse_int(q["start"], "start", low=0)
        else:
            try:
                start = self.app.browser.start_of(q.get("day") or "", q.get("time") or "")
            except ValueError:
                raise bad_request("day must look like 2026-12-06 and time like 15:00")
        return self.app.browser.grid(self._guide_filters(), q.get("q"), start, hours, offset, limit)

    def h_guide_airings(self):
        return self.app.browser.airings(self._guide_filters(), self.query.get("q"), *self._guide_page(),
                                        parse_int(self.query.get("since"), "since", 0, 0))

    def h_guide_airing(self):
        start = parse_int(self.query.get("start"), "start", low=0)
        if not self.query.get("row"):
            raise bad_request("row is required")
        airing = self.app.browser.airing(self._guide_filters(), self.query["row"], start, self.query.get("q"),
                                         self.query.get("title"), self.query.get("subtitle"))
        if airing is None:
            raise not_found("this program is no longer in the guide")
        return airing

    def h_guide_watch(self):
        """The Watch dialog's header and what the row can play."""
        if not self.query.get("row"):
            raise bad_request("row is required")
        self._need_row(self.query["row"])
        info = self.app.browser.watch_info(self.query["row"])
        if info is None:
            raise not_found("this row is no longer in the guide")
        return info

    # -- browser watches (the Guide page's player, and VLC through the .m3u)
    def _watch_target(self):
        row = self.query.get("row") or ""
        if not row:
            raise bad_request("row is required")
        feed = parse_int(self.query.get("feed"), "feed", default=0, low=0)
        # The feed by what it is (a provider's stream, or a Channels DVR channel), so a reorder or a disabled stream
        # between showing the feeds and Play never tunes another one. Only an older playlist sends a bare position.
        ident = None
        for pair in (("provider", "stream_id"), ("device", "number")):
            given = [self.query.get(k) or "" for k in pair]
            if any(given):
                if not all(given) or ident:
                    raise bad_request("a feed is provider and stream_id, or device and number")
                ident = dict(zip(pair, given))
        self._need_row(row)   # before the feed: GET, HEAD and the .m3u all come through here
        target = self.app.browser.watch_target(row, feed, ident)
        if target is None:
            raise ApiError(404, "unknown row or feed", {"reason": "cannot_play"})
        name = " ".join(str(target.get("name") or target.get("label") or "Watch").split())
        return row, feed, target, name

    def h_watch(self):
        """One long video/mp4 (or video/mp2t with format=ts) response of one feed of a Guide row. Errors before the
        first byte are JSON with a reason code. However it ends, ffmpeg and the source are stopped and the line is
        released (the hub kills the engine first)."""
        watchmod = lazy("app.watch")
        wid = self.query.get("wid") or ""
        if wid and not watchmod.WID.match(wid):
            raise bad_request("wid must be 8 to 40 letters, digits or dashes")
        fmt = self.query.get("format") or "mp4"
        if fmt not in ("mp4", "ts"):
            raise bad_request("format must be mp4 or ts")
        seq = self._watch_seq(self.query.get("seq"))
        _row, _feed, target, name = self._watch_target()
        ctype = "video/mp4" if fmt == "mp4" else "video/mp2t"
        if self.command == "HEAD":
            return self._send_bytes(200, b"", ctype, {"Cache-Control": "no-store"}, head_only=True)
        wid = wid or watchmod.Watches.new_id()
        # A tab closed while the source and ffmpeg start (seconds, before any byte) stops its watch then too.
        starting = threading.Event()
        threading.Thread(target=self._watch_starting, args=(wid, seq, starting), daemon=True).start()
        try:
            self._watch_stream(wid, target, name, fmt, ctype, seq, starting)
        finally:
            starting.set()

    def _watch_starting(self, wid, seq, starting):
        while not starting.wait(0.5):
            if self._client_gone():
                self.app.watches.stop(wid, seq=seq)
                return

    def _watch_stream(self, wid, target, name, fmt, ctype, seq, starting):
        watchmod = lazy("app.watch")
        self._drm_ended()   # as in h_stream
        try:
            watch = self.app.watches.play(wid, target, name, fmt,
                                          self.client_address[0], self.headers.get("User-Agent", ""), seq=seq,
                                          hevc=self.query.get("hevc") == "1")
        except watchmod.Refused as exc:
            raise ApiError(exc.status, exc.message, {"reason": exc.reason})
        self.close_connection = True
        left = False
        try:
            chunks = watch.pipe.chunks()
            first = next(chunks, None)
            starting.set()
            if first is None:
                watch.end()
                raise ApiError(503, "the stream ended before it started", {"reason": watch.reason})
            self._stream_socket()
            self._audit("watch", channel=name)
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            # A closed tab sends no stop: notice the closed socket even while nothing is being written.
            threading.Thread(target=self._watch_client, args=(watch,), daemon=True).start()
            self._send_live(first)
            for chunk in chunks:
                if chunk:
                    self._send_live(chunk)
        except DISCONNECT_ERRORS:
            left = True
        except OSError as exc:
            left = True
            log.debug("watch client %s went away: %s", self.client_address[0], exc)
        finally:
            watch.end("stopped" if left else None)

    def _watch_client(self, watch):
        while not watch.done.wait(1.0):
            if self._client_gone():
                watch.end("stopped")
                return

    def h_watch_m3u(self):
        """A one-entry playlist for VLC: coax's own address for this feed in MPEG-TS, no provider address or login."""
        row, _feed, target, name = self._watch_target()
        name = re.sub("[\ud800-\udfff]", "", str(name or ""))   # a surrogate name must not crash the playlist encode
        base = re.sub("[\ud800-\udfff]", "", ((self.app.store.get().get("server") or {}).get("base_url") or "").strip().rstrip("/"))
        if not base:
            raise ApiError(409, "Set the Base URL in coax Settings first", {"reason": "cannot_play"})
        pair = ("provider", "stream_id") if target.get("kind") == "stream" else ("device", "number")
        url = "%s/api/watch?%s" % (base, urllib.parse.urlencode(
            {"row": re.sub("[\ud800-\udfff]", "", str(row or "")),
             **{k: re.sub("[\ud800-\udfff]", "", str(target.get(k) or "")) for k in pair}, "format": "ts"}))
        body = "#EXTM3U\n#EXTINF:-1,%s\n%s\n" % (name, url)
        plain = re.sub(r'[^A-Za-z0-9 ._()&+-]', "_", name).strip() or "watch"
        disposition = 'attachment; filename="%s.m3u"; filename*=UTF-8\'\'%s' % (
            plain, urllib.parse.quote(name + ".m3u", safe=""))
        self._send_bytes(200, body.encode("utf-8"), "audio/x-mpegurl; charset=utf-8",
                         {"Cache-Control": "no-store", "Content-Disposition": disposition})

    def h_watch_status(self, wid):
        info = self.app.watches.status(wid)
        if info is None:
            raise ApiError(404, "no such watch", {"reason": "stopped"})
        return info

    def h_watch_stop(self, wid):
        body = self._body_object()
        self.app.watches.stop(wid, seq=self._watch_seq(body.get("seq", self.query.get("seq"))))
        return {}

    @staticmethod
    def _watch_seq(value):
        """The page's play number of a watch request (seq), None when it sent none (VLC, an older page)."""
        if value is None or value == "":
            return None
        if isinstance(value, bool):
            raise bad_request("seq must be a whole number")
        return parse_int(value, "seq", low=0)

    def _guide_stream(self, source):
        """The row of the provider stream that the query or body names."""
        row = self.app.browser.row("s:%s/%s" % (source.get("provider"), source.get("stream_id")))
        if row is None:
            raise not_found("unknown stream, or its provider is switched off")
        return row

    def _guide_new_channel(self, cfg, row):
        """(its catalog entry, the fields of a new channel, whether it is in an event group, the guide choices)"""
        entry = self.app.catalogs.get(row.provider)
        stream = entry["by_id"].get(row.stream_id) if entry else None
        if stream is None:      # a refresh since the row was built
            raise not_found("unknown stream")
        event = in_event_group(find_provider(cfg, row.provider), stream)
        # The row's name: a stream without a name in its M3U is named by its URL, login included. A group can have one too.
        group = lazy("app.guide").Logins(cfg).text(stream.get("group"))
        fields = channel_fields_from_stream(row.provider, dict(stream, name=row.name, group=group), event=event)
        return entry, fields, event, self.app.browser.guides(row, fields["guide"], event)

    @staticmethod
    def _guide_lineups(cfg):
        """The lineups that take new channels. The first is where they go by default (default_lineup)."""
        return [l for l in cfg["lineups"] if l.get("enabled", True) is not False]

    def h_guide_add_options(self):
        self._need_guide_stream()
        cfg, row = self.app.store.get(), self._guide_stream(self.query)
        _entry, fields, event, choices = self._guide_new_channel(cfg, row)
        # coax also writes an event guide for a channel without one whose stream's name is an event.
        event = event or (row.source == "events" and not fields["guide"]["station_id"])
        return {"name": fields["name"], "event": event, "choices": choices, "lineups": [
            {"id": l["id"], "name": l["name"], "guide": l["guide"], "default": i == 0}
            for i, l in enumerate(self._guide_lineups(cfg))]}

    def h_guide_add(self):
        body = self._body_object()
        name, lineup = body.get("name") or "", body.get("lineup") or ""
        if not isinstance(name, str) or not isinstance(lineup, str):
            raise bad_request("name and lineup must be text")
        row = self._guide_stream(body)
        # Before the update: the rows are built from the config and the catalog is parsed, so never while its lock is
        # held. Inside, only the catalog file's stamp is checked.
        entry, fields, event, choices = self._guide_new_channel(self.app.store.get(), row)
        browse = lazy("app.guide.browse")

        def mutate(cfg):
            if find_provider(cfg, row.provider).get("enabled", True) is False:
                raise not_found("the provider is switched off")
            if self.app.catalogs.stamp(row.provider) != entry["stamp"]:
                raise CatalogChanged()
            state, channel_id = browse.streams_on_channels(cfg, {row.provider: entry}).get(
                (row.provider, row.stream_id), ("", None))
            if channel_id is not None:
                raise ApiError(409, "this stream is already on a channel", {
                    "channel_id": channel_id, "state": state,
                    "channel_name": browse.channel_name(find_channel(cfg, channel_id), lazy("app.guide").Logins(cfg))})
            if in_event_group(find_provider(cfg, row.provider), entry["by_id"][row.stream_id]) != event:
                raise bad_request("the event groups changed, and with them the guide of this stream")
            if body.get("guide") not in [c["guide"] for c in choices]:
                raise bad_request("this guide is not one of the stream's choices (any more)")
            if lineup and lineup not in [l["id"] for l in self._guide_lineups(cfg)]:
                raise bad_request("unknown lineup, or it is switched off")
            channel = configmod.new_channel(cfg, dict(fields, name=name.strip() or fields["name"], guide=body["guide"]))
            channel["number"] = next_free_number(cfg)
            cfg["channels"].append(channel)
            self._apply_lineups(cfg, channel["id"], [lineup] if lineup else self._default_lineups(cfg, {}))
            return channel
        try:
            channel = self.app.store.update(mutate)
        except CatalogChanged:      # a refresh since it was read: read it again outside the lock, once
            entry, fields, event, choices = self._guide_new_channel(self.app.store.get(), row)
            channel = self.app.store.update(mutate)
        log.info("added channel %s from the Guide page", channel["id"])
        cfg = self.app.store.get()
        view = self._channel_view(channel, cfg, self._lineup_map(cfg))
        logins = lazy("app.guide").Logins(cfg)
        view["logo"] = logins.link(view["logo"])
        for ref in view["streams"]:
            ref["name"], ref["group"] = logins.text(ref["name"]), logins.text(ref["group"])
        return view

    def h_guide_backup_targets(self):
        self._need_guide_stream()
        return {"channels": self.app.browser.backup_targets(self._guide_stream(self.query))}

    # ------------------------------------------------------------ guide
    def _cdvr_url(self):
        url = (self.app.store.get()["channels_dvr"].get("url") or "").strip().rstrip("/")
        if not url:
            raise bad_request("set the Channels DVR URL in Settings first")
        return url

    def h_gracenote_search(self):
        query = (self.query.get("q") or "").strip()
        if not query:
            raise bad_request("q is required")
        gracenote = lazy("app.guide.gracenote")
        cdvr = self._cdvr_url()
        local, wide, problem = [], [], None
        countries = self._countries(None)
        if countries:
            try:
                index = gracenote.lineup_index(cdvr, countries)
                matcher = gracenote.Matcher(index.get("stations") or {})
                if query.isdigit() and query in matcher.by_id:
                    local = [matcher.by_id[query]]
                local += [s for s in matcher.search(query, limit=40) if s not in local]
            except Exception as exc:  # noqa: BLE001 - local index is a speed-up, not required
                log.warning("gracenote: local lineup search failed: %s", exc)
        if self.query.get("local") != "1" and len(query) >= 2:
            try:
                # deep=1: the fuzzy fallback (many spellings, ranked), for channels normal search cannot find.
                wide = gracenote.deep_search(cdvr, query) if self.query.get("deep") == "1" \
                    else gracenote.search(cdvr, query)
            except Exception as exc:  # noqa: BLE001
                problem = "Channels DVR search failed: %s" % exc
        seen = {s["station_id"] for s in local}
        results = local + [s for s in wide if s["station_id"] not in seen]
        if not results and problem:
            raise ApiError(502, problem)
        return {"results": results[:60]}

    def _countries(self, value):
        """Parse countries for lineup restriction: "USA:10001,CAN:M5V 3L9" or [["USA", "10001"], ...].
        Without an explicit value, the Gracenote regions from Settings are used."""
        if value in (None, "", []):
            regions = (self.app.store.get().get("gracenote") or {}).get("regions") or []
            pairs = [(str(r.get("country", "")).strip().upper(), str(r.get("postal", "")).strip())
                     for r in regions if isinstance(r, dict)]
            return [p for p in pairs if re.match(r"^[A-Z]{3}$", p[0]) and p[1]] or None
        pairs = []
        items = value.split(",") if isinstance(value, str) else value
        if not isinstance(items, list):
            raise bad_request("countries must be like USA:10001,CAN:M5V3L9")
        for item in items:
            if isinstance(item, str):
                country, _, postal = item.strip().partition(":")
            elif isinstance(item, (list, tuple)) and len(item) == 2:
                country, postal = item
            elif isinstance(item, dict):
                country, postal = item.get("country", ""), item.get("postal", "")
            else:
                raise bad_request("countries must be like USA:10001,CAN:M5V3L9")
            country, postal = str(country).strip().upper(), str(postal).strip()
            if not re.match(r"^[A-Z]{3}$", country) or not postal:
                raise bad_request("each country needs a 3-letter code and a postal code, like USA:10001")
            pairs.append((country, postal))
        return pairs or None

    def _suggest_for(self, gracenote, cdvr, channel=None, name=None, countries=None, wide=False):
        name = name or channel["name"]
        tvg_id = channel["guide"].get("xmltv_id", "") if channel else ""
        return call_flexible(gracenote.suggest, name, cdvr_url=cdvr, tvg_id=tvg_id, countries=countries,
                             wide=wide)

    def h_gracenote_suggest(self):
        cfg = self.app.store.get()
        channel = None
        name = (self.query.get("name") or "").strip()
        if self.query.get("channel"):
            channel = find_channel(cfg, parse_int(self.query["channel"], "channel"))
        if not channel and not name:
            raise bad_request("channel or name is required")
        gracenote = lazy("app.guide.gracenote")
        countries = self._countries(self.query.get("countries"))
        wide = self.query.get("wide") in ("1", "true")
        return {"result": self._suggest_for(gracenote, self._cdvr_url(), channel, name, countries, wide)}

    def h_gracenote_bulk_suggest(self):
        body = self._body_object()
        cfg = self.app.store.get()
        ids = self._ids(body, required=False)
        if ids is None:
            ids = [c["id"] for c in cfg["channels"]
                   if c["guide"]["mode"] in ("gracenote", "none") and not c["guide"].get("station_id")]
        channels = [find_channel(cfg, cid) for cid in ids]
        cdvr = self._cdvr_url()
        countries = self._countries(body.get("countries"))
        gracenote = lazy("app.guide.gracenote")
        results = {}
        bulk = getattr(gracenote, "bulk_suggest", None)
        if callable(bulk):
            inputs = [dict(id=c["id"], name=c["name"], tvg_id=c["guide"].get("xmltv_id", "")) for c in channels]
            raw = call_flexible(bulk, inputs, cdvr_url=cdvr, countries=countries)
            if isinstance(raw, dict):
                results = {str(k): v for k, v in raw.items()}
            else:
                results = {str(c["id"]): r for c, r in zip(channels, raw or [])}
        else:
            for channel in channels:
                try:
                    results[str(channel["id"])] = self._suggest_for(gracenote, cdvr, channel, countries=countries)
                except Exception as exc:  # noqa: BLE001 - one bad lookup does not stop the batch
                    log.warning("gracenote suggestion for %s failed: %s", channel["name"], exc)
                    results[str(channel["id"])] = {"error": str(exc)}
        return {"results": results}

    def h_xmltv_ids(self):
        cfg = self.app.store.get()
        pid = self.query.get("provider") or self.query.get("source")
        if not pid:
            raise bad_request("provider is required")
        if not any(x["id"] == pid for x in cfg["providers"] + cfg["xmltv_sources"]):
            raise not_found("unknown provider or XMLTV source %s" % pid)
        text = (self.query.get("q") or "").strip().lower()
        limit = parse_int(self.query.get("limit"), "limit", 200, 1, 5000)
        items = load_xmltv_ids(self.app.store.data_dir, pid)
        context = (self.query.get("context") or "").strip().lower()
        if text or context:
            items = search_xmltv_items(items, text, context)
        return {"provider": pid, "total": len(items), "items": items[:limit]}

    # ------------------------------------------------------------ XMLTV sources
    def _source_fields(self, body, source):
        for key in ("name", "url", "refresh_hours"):
            if key in body:
                value = body[key]
                source[key] = value.strip() if isinstance(value, str) else value
        return source

    def h_xmltv_sources_list(self):
        cfg = self.app.store.get()
        return {"sources": [self._source_view(s) for s in cfg["xmltv_sources"]]}

    def _source_view(self, source):
        return copy.deepcopy(source) if self.is_admin else shown_source(source)

    def h_xmltv_sources_create(self):
        body = self._body_object()

        def mutate(cfg):
            taken = {x["id"] for x in cfg["xmltv_sources"]} | {p["id"] for p in cfg["providers"]}
            source = self._source_fields(body, configmod.default_xmltv_source())
            source["id"] = configmod.next_id("x", taken)
            cfg["xmltv_sources"].append(source)
            return source
        source = self.app.store.update(mutate)
        log.info("XMLTV source %s added", source["name"])
        wake_scheduler(guide=True)
        return self._source_view(source)

    def h_xmltv_source_update(self, source_id):
        body = self._body_object()

        def mutate(cfg):
            for source in cfg["xmltv_sources"]:
                if source["id"] == source_id:
                    if not self.is_admin:
                        keep_source_url(body, source)
                    return self._source_fields(body, source)
            raise not_found("unknown XMLTV source %s" % source_id)
        source = self.app.store.update(mutate)
        wake_scheduler(guide=True)
        return self._source_view(source)

    def h_xmltv_source_delete(self, source_id):
        def mutate(cfg):
            if not any(x["id"] == source_id for x in cfg["xmltv_sources"]):
                raise not_found("unknown XMLTV source %s" % source_id)
            cfg["xmltv_sources"] = [x for x in cfg["xmltv_sources"] if x["id"] != source_id]
            cleared = 0
            for channel in cfg["channels"]:
                if channel["guide"].get("xmltv_provider") == source_id:
                    channel["guide"]["xmltv_provider"] = ""
                    channel["guide"]["xmltv_id"] = ""
                    cleared += 1
            return cleared
        cleared = self.app.store.update(mutate)
        forget_source_ids(source_id)
        return {"deleted": source_id, "channels_cleared": cleared}

    # ------------------------------------------------------------ one-screen setup
    def h_automatch_start(self):
        """Start Auto-match in the background so leaving the page does not stop it."""
        body = self._body_object()
        ids = self._ids(body)
        app = self.app
        with app.automatch_lock:
            job = app.automatch_job
            if job and job["state"] == "running":
                return self._job_view(job)
            job = {"id": "%x" % int(time.time() * 1000), "state": "running", "done": 0, "total": len(ids) * 2,
                   "phase": "guide", "ids": ids, "started": time.time(), "finished": None, "result": None,
                   "error": None}
            app.automatch_job = job
        log.info("auto-match started for %d channels", len(ids))

        def run():
            try:
                job["result"] = self._automatch_compute(body, ids, job)
                job["finished"] = time.time()
                job["done"] = job["total"]
                if app.automatch_job is job:   # not after a backup restore dropped it
                    app.save_automatch(dict(job, state="done"))   # on disk before any page can see it finished
                job["state"] = "done"
                log.info("auto-match finished in %.0fs", time.time() - job["started"])
            except Exception as exc:  # noqa: BLE001
                job["state"], job["error"] = "error", (exc.message if isinstance(exc, ApiError) else str(exc))
                log.warning("auto-match failed: %s", job["error"])
            finally:
                job["finished"] = time.time()
                job["done"] = job["total"]
        threading.Thread(target=run, name="coax-automatch", daemon=True).start()
        return self._job_view(job)

    def h_automatch_job(self):
        job = self.app.automatch_job
        if not job:
            return {"state": "none"}
        view = self._job_view(job)
        if job["state"] == "done" and self.query.get("result") == "1":
            view["result"] = self._named(job["result"])
        return view

    def h_suggestions_get(self):
        app = self.app
        with app.suggestions_lock:
            d = app.suggestions
            return {"rev": d.get("rev", 0), "job_id": d.get("job_id"), "pending": self._named(d.get("pending") or {}),
                    "saved_at": d.get("saved_at")}

    def h_suggestions_put(self):
        """Keep the unsaved suggestions as they are. Never applies anything: Save on the Channels page does that.
        `rev` must match the stored one, so a stale page (another tab or device) cannot overwrite newer work."""
        body = self._body_object()
        pending, rev = body.get("pending"), body.get("rev")
        if not isinstance(pending, dict) or not all(re.match(r"^\d+$", str(k)) and isinstance(v, dict)
                                                    for k, v in pending.items()):
            raise bad_request("pending must be an object of channel id -> suggestion")
        if not isinstance(rev, int) or isinstance(rev, bool):
            raise bad_request("rev is required")
        job_id = body.get("job_id")
        if job_id is not None and not isinstance(job_id, str):
            raise bad_request("job_id must be a string")
        app = self.app
        with app.suggestions_lock:
            cur = app.suggestions.get("rev", 0)
            if rev != cur:
                raise ApiError(409, "the suggestions changed in another window")
            data = {"rev": cur + 1, "job_id": job_id, "pending": pending, "saved_at": now_iso()}
            configmod.atomic_write(app.suggestions_path, json.dumps(data).encode())
            app.suggestions = data
        return {"rev": data["rev"], "saved_at": data["saved_at"]}

    @staticmethod
    def _job_view(job):
        return {k: job[k] for k in JOB_KEYS}

    def _event_ids(self, cfg, channels):
        """Ids of the channels in an event group, each looked up once. A lookup that raises makes that channel an
        ordinary one (logged once)."""
        events = lazy("app.guide.events")
        found, failed = set(), False
        for c in channels:
            try:
                if events.event_group(cfg, c):
                    found.add(c["id"])
            except Exception:  # noqa: BLE001 - an unreadable lookup means an ordinary channel
                if not failed:
                    log.exception("event group lookup failed")
                    failed = True
        return found

    def _automatch_compute(self, body, ids, job):
        cfg = self.app.store.get()
        channels = [find_channel(cfg, cid) for cid in ids]
        out = {str(c["id"]): {"guide": [], "backups": []} for c in channels}
        # Event channels (slots and teams) carry an XMLTV guide coax writes itself: no station, no backups.
        event_ids = self._event_ids(cfg, channels)
        for cid in event_ids:
            out[str(cid)].update(guide_status="event")
        channels_all, channels = channels, [c for c in channels if c["id"] not in event_ids]

        # Gracenote suggestions (one batch; Channels DVR URL optional so backups still work without it).
        cdvr = (cfg["channels_dvr"].get("url") or "").strip().rstrip("/")
        countries = self._countries(body.get("countries"))
        try:
            gracenote = lazy("app.guide.gracenote")
            inputs = [dict(id=c["id"], name=c["name"], tvg_id=c["guide"].get("xmltv_id", "")) for c in channels]
            tick = (lambda n: job.__setitem__("done", n)) if job else None
            raw = call_flexible(gracenote.bulk_suggest, inputs, cdvr_url=cdvr, countries=countries,
                                progress=tick) or []
            if isinstance(raw, dict):
                pairs = [(str(k), v) for k, v in raw.items()]
            else:
                pairs = [(str(c["id"]), r) for c, r in zip(channels, raw)]
            for cid, result in pairs:
                if cid not in out or not isinstance(result, dict):
                    continue
                out[cid].update(guide=result.get("candidates") or [], guide_status=result.get("status"),
                                guide_reason=result.get("reason", ""), guide_best=result.get("best"))
        except Exception as exc:  # noqa: BLE001 - guide problems never block backup matching
            message = exc.message if isinstance(exc, ApiError) else str(exc)
            log.warning("automatch: gracenote suggestions failed: %s", message)
            for cid, item in out.items():
                if int(cid) not in event_ids:
                    item["guide_error"] = message

        # Backup stream suggestions across every provider's catalog.
        try:
            backups = importlib.import_module("app.backups")
            suggest = getattr(backups, "suggest", None)
        except ImportError:
            suggest = None
        if callable(suggest):
            catalogs = self._picked_catalogs(cfg)
            # Streams of the Auto-match regions' countries only (a US channel once took "Nat Geo Wild HD" from a UK
            # group); a stream with no country mark counts, as in Match the TV lineup.
            match = lazy("app.guide.match")
            allowed = {c for c, _ in countries} if countries else match.regions(cfg)
            for cat in catalogs.values():
                cat["streams"] = [s for s in cat["streams"]
                                  if match.country(s.get("name"), s.get("group")) in (None, *allowed)]
            if job:
                job["phase"], job["done"] = "backups", len(channels_all)
            own_first = getattr(backups, "own_group_first", None)
            fc_groups = self._fc_groups(cfg) if own_first else {}
            for n, channel in enumerate(channels_all, 1):
                if job:
                    job["done"] = len(channels_all) + n
                if channel["id"] in event_ids:
                    continue
                try:
                    found = list(call_flexible(suggest, copy.deepcopy(channel), catalogs, limit=1000) or [])
                    tuners = lazy("app.providers.tuners")
                    key = tuners.keyer(cfg)    # the other path to a tuner channel it has is no new stream
                    found = tuners.unique(cfg, found, {key(r) for r in channel["streams"]})
                    fill = getattr(backups, "fill_iptv", None)
                    if fill:
                        off = {str(p["id"]) for p in cfg["providers"] if p.get("enabled", True) is False}
                        have = [r["provider"] for r in tuners.route(cfg, channel["streams"])
                                if not r.get("disabled") and str(r["provider"]) not in off]
                        found = fill(found, cfg["providers"], channel["name"], have)
                    # FastChannels: the channel's own group, then the order of its Groups dialog. Only the sure
                    # ones: a doubtful match in a small group is no sign of the channel's own.
                    if own_first:
                        found = own_first(found, lambda r: r.get("sure") and fc_groups.get((r["provider"], r["stream_id"])))
                    out[str(channel["id"])]["backups"] = found[:getattr(backups, "MAX_SUGGESTIONS", 10)]
                except Exception as exc:  # noqa: BLE001 - one channel never stops the batch
                    log.warning("automatch: backup suggestions for %s failed: %s", channel["name"], exc)
                    out[str(channel["id"])]["backups_error"] = str(exc)
        return out

    def _fc_groups(self, cfg):
        """backups.fc_groups of the FastChannels providers' whole catalogs."""
        catalogs = {}
        for provider in cfg["providers"]:
            if provider.get("type") == "fastchannels":
                try:
                    catalogs[provider["id"]] = (self.app.catalogs.get(provider["id"]) or {}).get("catalog") or {}
                except ApiError:
                    pass
        return lazy("app.backups").fc_groups(cfg["providers"], catalogs)

    def _picked_catalogs(self, cfg):
        """{provider id: catalog} of the providers switched on, each cut down to its picked groups."""
        catalogs = {}
        for provider in cfg["providers"]:
            if provider.get("enabled", True) is False:
                continue   # switched off: none of its streams become backups
            try:
                entry = self.app.catalogs.get(provider["id"])
            except ApiError:
                entry = None
            if entry:
                # Only streams from the groups picked for this provider can become backups; a provider with
                # no groups picked offers none (its whole catalog once matched a Polish Comedy Central).
                selected = set(provider.get("groups") or [])
                catalog = entry["catalog"]
                # FastChannels' groups are the services signed in there, one network each ("C-SPAN TVE", "NFL"): a
                # group not picked still offers its channel's own feed. Its free streaming groups (Pluto TV, Plex)
                # stay out unless picked, as does every IPTV group.
                fc = provider.get("type") == "fastchannels"
                backups = importlib.import_module("app.backups")
                catalog = dict(catalog, streams=[s for s in catalog.get("streams") or []
                                                 if (s.get("group") or "") in selected
                                                 or (fc and not backups.FAST.search(s.get("group") or ""))])
                catalogs[provider["id"]] = catalog
        return catalogs

    def _catalog_or_none(self, provider_id):
        try:
            return self.app.catalogs.get(provider_id)
        except ApiError:
            return None

    # Match the TV lineup: Auto-match the other way round, from the TV lineup's stations to streams.
    def h_lineup_match(self, lineup_id):
        job = self.app.lineup_match
        return dict(job) if job and job["lineup"] == lineup_id else {"state": "none"}

    def h_lineup_match_start(self, lineup_id):
        app = self.app
        lineup = find_lineup(app.store.get(), lineup_id)
        if not lineup.get("number_lineup"):
            raise bad_request("pick a TV provider's channel numbers for this lineup first")
        if lineup.get("enabled", True) is False:
            raise bad_request("switch the lineup on first: a lineup switched off takes no new channels")
        with app.automatch_lock:
            job = app.lineup_match
            if job and job["state"] == "running":
                if job["lineup"] != lineup_id:
                    raise ApiError(409, "another lineup is being matched: wait for it to finish")
                return dict(job)
            job = app.lineup_match = {"lineup": lineup_id, "state": "running", "done": 0, "total": 0, "error": None,
                                      "created": 0, "off": 0, "missing": 0}

        def run():
            try:
                self._lineup_match(lineup_id, job)
                job["state"] = "done"
                log.info("lineup match for %s: %d channels added, %d more switched off for review, %d not found",
                         lineup_id, job["created"], job["off"], job["missing"])
            except Exception as exc:  # noqa: BLE001
                job["state"], job["error"] = "error", (exc.message if isinstance(exc, ApiError) else str(exc))
                log.warning("lineup match failed: %s", job["error"])
        threading.Thread(target=run, name="coax-lineup-match", daemon=True).start()
        return dict(job)

    def _lineup_match(self, lineup_id, job):
        """A channel for each network of the lineup's TV lineup that no channel has yet and a stream is found for:
        switched on with every sure stream (FastChannels first, then the Providers page order), switched off with
        the best doubtful one when none is sure, so a doubtful match never plays before the user turns it on."""
        cfg = self.app.store.get()
        lineup = find_lineup(cfg, lineup_id)
        gracenote, backups = lazy("app.guide.gracenote"), importlib.import_module("app.backups")
        cdvr = (cfg["channels_dvr"].get("url") or "").strip().rstrip("/")
        numbers = gracenote.lineup_numbers(cdvr, lineup["number_lineup"])
        if not numbers.get("stations"):
            raise ApiError(502, "the TV provider's channels could not be read")
        regions = gracenote.regions_of(cfg)
        matcher = gracenote.cached_matcher(regions)
        if matcher is None:
            raise bad_request("the station list of your Auto-match region is not ready: set the region in Settings "
                              "and run Auto-match once")
        have = set()
        for ch in cfg["channels"]:
            n = (gracenote.number_for(numbers, ch["guide"], matcher)
                 or gracenote.number_by_name(numbers, matcher, ch["guide"], ch.get("name") or ""))
            if n:
                have.add(n)
        stations = gracenote.lineup_stations(numbers, matcher, have)
        job["total"] = len(stations)
        catalogs = self._picked_catalogs(cfg)
        by_id = {p["id"]: p for p in cfg["providers"]}
        for pid, cat in catalogs.items():    # never an event slot, never a stream FastChannels says cannot play
            cat["streams"] = [s for s in cat["streams"] if not in_event_group(by_id[pid], s) and not s.get("fc_state")
                              and not fcsources.refused(by_id[pid], s)]
        first = [p["id"] for p in cfg["providers"] if p.get("type") == "fastchannels"]
        used = {(r["provider"], r["stream_id"]) for c in cfg["channels"] for r in c["streams"]}
        # Streams of the TV lineup's own country only ("USA-CA04487-X"); a stream with no country mark counts.
        found = backups.for_lineup(stations, catalogs, used=used, first=first,
                                   allowed={lineup["number_lineup"][:3].upper()},
                                   progress=lambda n: job.__setitem__("done", n), groups=self._fc_groups(cfg))
        streams = {(pid, str(s.get("stream_id"))): s for pid, cat in catalogs.items() for s in cat["streams"]}
        # Streams a refresh took away or renamed while the match ran are not saved.
        gone = {key for key in streams if key[1] not in ((self._catalog_or_none(key[0]) or {}).get("by_id") or {})}

        def station_for(f, top):
            """The guide station of the new channel: the stream's own (FastChannels), else the TV lineup's station of
            the stream's feed. An East stream never gets a Pacific station (its guide would be hours off): it gets the
            network's own station, or none, and Auto-match finds it. The number comes from the name either way."""
            own = str(streams[(top["provider"], top["stream_id"])].get("station_id") or "").strip()
            if own:
                return own, ""
            west = backups.describe(top["name"])["region"] == "WEST"
            fits = [(sid, call) for sid, call in f["ids"] if (sid in f["pacific"]) == west]
            if (f["station_id"] in f["pacific"]) == west:
                return f["station_id"], f["call_sign"]
            return fits[0] if fits else ((f["east"], "") if not west else ("", ""))

        def mutate(c):
            target = find_lineup(c, lineup_id)
            if target.get("enabled", True) is False:   # switched off while the match ran
                raise bad_request("the lineup was switched off: switch it on and match again")
            if target.get("number_lineup") != lineup["number_lineup"]:
                raise bad_request("the lineup's TV provider changed: match again")
            tuners = lazy("app.providers.tuners")
            key = tuners.keyer(c)
            taken = {key(r) for ch in c["channels"] for r in ch["streams"]}
            known = {p["id"] for p in c["providers"]}
            for f in found:
                picks = tuners.unique(c, [s for s in (f["sure"] or f["doubt"])
                                          if (s["provider"], s["stream_id"]) not in gone and s["provider"] in known],
                                      taken)
                picks = backups.fill_iptv(picks, c["providers"], f["name"]) if f["sure"] else picks[:1]     # one doubtful stream, the best still free
                if not picks:
                    continue
                top = picks[0]
                fields = channel_fields_from_stream(top["provider"], streams[(top["provider"], top["stream_id"])])
                fields["streams"] = [{"provider": s["provider"], "stream_id": s["stream_id"]} for s in picks]
                fields["enabled"] = bool(f["sure"])
                station, call = station_for(f, top)
                fields["guide"] = {"mode": "gracenote", "station_id": station, "call_sign": call,
                                   "station_name": f["name"], "xmltv_id": "", "xmltv_provider": "",
                                   "confidence": round(min(top["score"], 1.0), 2)}
                channel = configmod.new_channel(c, fields)
                channel["number"] = next_free_number(c)
                if not f["sure"]:
                    channel["lineup_match"] = True   # Channels page: To review, until switched on or left as is
                c["channels"].append(channel)
                self._apply_lineups(c, channel["id"], [lineup_id])
                taken.update(key(s) for s in picks)
                job["created" if f["sure"] else "off"] += 1
        self.app.store.update(mutate)
        job["missing"] = len(stations) - job["created"] - job["off"]

    def h_channels_apply(self):
        body = self._body_object()
        entries = body.get("channels")
        if not isinstance(entries, list) or not entries:
            raise bad_request("channels must be a non-empty list of {id, guide?, streams?}")
        changes = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise bad_request("each entry of channels must be an object")
            cid = entry.get("id")
            if not isinstance(cid, int) or isinstance(cid, bool):
                raise bad_request("each entry of channels needs an integer id")
            guide = entry.get("guide")
            if guide is not None:
                if not isinstance(guide, dict):
                    raise bad_request("channel %s: guide must be an object" % cid)
                # Keep the fields coax uses; ignore any others instead of failing the whole save.
                allowed = {"mode", "station_id", "xmltv_id", "xmltv_provider", "call_sign", "station_name",
                           "confidence", "reviewed"}
                guide = {k: v for k, v in guide.items() if k in allowed}
                entry["guide"] = guide
            streams = stream_refs(entry["streams"], "channel %s streams" % cid) if "streams" in entry else None
            if streams is not None and len({(r["provider"], r["stream_id"]) for r in streams}) != len(streams):
                raise bad_request("channel %s: a stream is listed twice" % cid)
            add = stream_refs(entry["add_streams"], "channel %s add_streams" % cid) if "add_streams" in entry else None
            if add:
                # A suggestion held from a provider deleted since cannot be added; skip it, keep the rest.
                known = {p["id"] for p in self.app.store.get()["providers"]}
                dropped = [r for r in add if r["provider"] not in known]
                if dropped:
                    log.warning("channel %s: skipped %d suggested backups from deleted providers", cid, len(dropped))
                    add = [r for r in add if r["provider"] in known]
            changes.append((cid, guide, streams, add))
        if len({c[0] for c in changes}) != len(changes):
            raise bad_request("a channel is listed twice")
        # Read once, outside the save: the catalogs are not the config's.
        fc = self._fc_groups(self.app.store.get()) if any(c[3] for c in changes) else {}

        def mutate(cfg):
            # Resulting-state guards for the whole batch (this route saves atomically): a
            # replaced/added stream list can split a direct-HLS lineup into a source
            # collision, newly send a channel at a live game's number, or strand it with
            # no enabled stream. Any refusal aborts the save unchanged, like the PUT's.
            baselines = {}
            for cid, _guide, _streams, _add in changes:
                channel = find_channel(cfg, cid)
                lineup_ids = {l["id"] for l in cfg["lineups"] if cid in l["channels"]}
                baselines[cid] = (_sent_baseline(cfg, cid, lineup_ids, want_sent=True),
                                  any(not r.get("disabled") for r in channel["streams"]))
            for cid, guide, streams, add in changes:
                channel = find_channel(cfg, cid)
                if guide is not None:
                    channel["guide"].update(guide)
                if streams is not None:
                    channel["streams"] = streams
                if add:
                    have = {(s["provider"], str(s["stream_id"])) for s in channel["streams"]}
                    fresh = []
                    for r in add:
                        if (r["provider"], str(r["stream_id"])) not in have:
                            fresh.append(r)
                            have.add((r["provider"], str(r["stream_id"])))
                    # Streams being added follow the provider priority (the Providers page order).
                    rank = {p["id"]: i for i, p in enumerate(cfg["providers"])}
                    channel["streams"] = lazy("app.backups").by_priority(
                        channel["streams"] + fresh, rank, {(r["provider"], str(r["stream_id"])) for r in fresh})
                    # FastChannels' go by group, the channel's own, then the order of its Groups dialog: the ones
                    # it had too (asked for: the own group's feed becomes the main one), in the places they hold.
                    # A disabled one stays where it is.
                    group_of = lambda r: not r.get("disabled") and fc.get((str(r["provider"]), str(r["stream_id"])))
                    if any(group_of(r) for r in fresh):
                        channel["streams"] = lazy("app.backups").own_group_first(channel["streams"], group_of)
            for cid, _guide, _streams, _add in changes:
                channel = find_channel(cfg, cid)
                (orig_clashes, orig_sent, before_games), had_enabled = baselines[cid]
                if had_enabled and not any(not r.get("disabled") for r in channel["streams"]):
                    raise ApiError(400, "keep at least one stream of the channel enabled",
                                   {"code": "keep_one_enabled"})
                refusal = _resulting_state_refusal(cfg, channel, orig_clashes,
                                                   lambda lid, sent=orig_sent: lid not in sent,
                                                   before_games=before_games)
                if refusal:
                    kind, detail, lineup = refusal
                    if kind == "clash":
                        raise bad_request("this save would make lineup %s share Channels DVR source %s with "
                                          "lineup %s; delete one lineup and recreate it under another id"
                                          % (lineup["id"], detail[0], detail[1]))
                    raise bad_request("number %s is held by a live game channel in lineup %s"
                                      % (format_number(detail[0]), lineup["id"]))
            return [c[0] for c in changes]
        updated = self.app.store.update(mutate)   # validated and saved in one atomic write
        log.info("applied guide and backup choices to %d channels", len(updated))
        cfg = self.app.store.get()
        lineup_map = self._lineup_map(cfg)
        return {"updated": updated,
                "channels": [self._channel_view(find_channel(cfg, cid), cfg, lineup_map) for cid in updated]}

    # ------------------------------------------------------------ lineups
    def h_lineups_list(self):
        label = self._group_label()
        return {"lineups": [rename_groups(l, label) for l in copy.deepcopy(self.app.store.get()["lineups"])]}

    @staticmethod
    def _lineup_source_clash(cfg, lineup):
        """channels_dvr.source_clash: at creation/edit (and again at each sync write) a colliding
        lineup is refused; an existing colliding config still loads (validate must not refuse to
        start coax over it)."""
        return lazy("app.channels_dvr").source_clash(cfg, lineup)

    def h_lineups_create(self):
        body = self._body_object()
        name = body.get("name")
        if not isinstance(name, str) or not name.strip():
            raise bad_request("name is required")
        lineup_id = body.get("id") or re.sub(r"[^a-z0-9_-]+", "-", name.strip().lower()).strip("-_") or "lineup"
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", str(lineup_id)):
            # guide.check_id requires a leading alphanumeric (the id names the lineup's XMLTV file); an id
            # starting with - or _ passed config validation but 500'd every XMLTV read.
            raise bad_request("lineup id must start with a letter or digit and use only letters, digits, - and _")
        number_lineup = self._number_lineup(body)   # reads the DVR: never inside the store lock

        def mutate(cfg):
            ids = {l["id"] for l in cfg["lineups"]}
            explicit = bool(body.get("id"))
            if explicit and lineup_id in ids:
                raise ApiError(409, "lineup %s already exists" % lineup_id)
            if body.get("all_channels") is True:
                members = [c["id"] for c in cfg["channels"]]
            else:
                members = body.get("channels", [])
            def suffixed(count):
                suffix = "-%d" % count
                return lineup_id[:64 - len(suffix)].rstrip("-_") + suffix

            final, n = lineup_id, 2
            while True:
                if final in ids:
                    final, n = suffixed(n), n + 1
                    continue
                lineup = {"id": final, "name": name.strip(), "guide": body.get("guide") or "per-channel",
                          "sort": body.get("sort") if body.get("sort") in configmod.LINEUP_SORTS else "manual",
                          "start_number": int(str(body["start_number"]).strip()) if str(body.get("start_number") or "").strip().isascii()
                          and str(body.get("start_number") or "").strip().isdecimal()
                          and len(str(body.get("start_number") or "").strip()) <= 9 else None,
                          "number_lineup": number_lineup,
                          "number_lineup_name": self._tv_name(body) if number_lineup else "",
                          "block_start": (int(str(body["block_start"]).strip()) or None) if str(body.get("block_start") or "").strip().isascii()
                          and str(body.get("block_start") or "").strip().isdecimal()
                          and len(str(body.get("block_start") or "").strip()) <= 9 else None,
                          "tuner_numbers": body.get("tuner_numbers") is not False,
                          "direct_hls": body.get("direct_hls") is True,
                          "channels": members}
                cfg["lineups"].append(lineup)
                clash = self._lineup_source_clash(cfg, lineup)
                if not clash:
                    return lineup
                cfg["lineups"].pop()
                if explicit:
                    raise bad_request("lineup id %s would share Channels DVR source %s with lineup %s; "
                                      "choose another id" % (final, clash[0], clash[1]))
                final, n = suffixed(n), n + 1
        return self.app.store.update(mutate)

    @staticmethod
    def _tv_name(body):
        """The TV lineup's name as the page read it from Gracenote ("Xfinity San Francisco"): a label only."""
        name = body.get("number_lineup_name") or ""
        if not isinstance(name, str) or len(name) > 80:
            raise bad_request("number_lineup_name must be a short name")
        return name.strip()

    def _number_lineup(self, body, current=""):
        """The real TV lineup a coax lineup takes its numbers from, fetched now so a wrong one fails the save and
        the first playlist already has the numbers. An unchanged one is not fetched again, so editing a lineup's
        name or guide works while the DVR is down."""
        lid = str(body.get("number_lineup") or "").strip()
        if lid and lid != current:
            if not re.match(r"^[A-Za-z0-9-]{1,64}$", lid):
                raise bad_request("number_lineup must be a Gracenote lineup id")
            gracenote = lazy("app.guide.gracenote")
            try:
                gracenote.fetch_numbers(self._cdvr_url(), lid)
            except Exception as exc:  # noqa: BLE001 - GracenoteError and unreachable alike
                raise bad_request(f"could not read the channel numbers of {lid}: {exc}")
            app = self.app
            cdvr = self._cdvr_url()
            regions = gracenote.regions_of(app.store.get())
            key = (cdvr, tuple(regions))

            def build():
                failed = False
                try:
                    # The numbers by name and of an SD channel's HD twin need the region's station index, which only
                    # Auto-match and the station search made: without it the lineup went out with other numbers and
                    # renumbered itself in Channels DVR when the index appeared. Read from disk once it is there.
                    gracenote.lineup_index(cdvr, regions)
                except Exception as exc:  # noqa: BLE001 - the numbers by station still apply; never fails the save
                    failed = True
                    log.warning("could not read the station index for the TV lineup numbers of %s: %s", lid, exc)
                finally:
                    with app.number_lock:
                        app.number_indexes.pop(key, None)
                        if failed:
                            app.number_index_failure = (key, time.monotonic() + 300)

            with app.number_lock:
                # A retry after a slow failure gets the same station-only fallback as a fast failure.
                failure = app.number_index_failure
                if failure and failure[0] == key and time.monotonic() < failure[1]:
                    return lid
                worker = app.number_indexes.get(key)
                if worker is None:
                    worker = threading.Thread(target=build, daemon=True, name="coax-number-index")
                    worker.start()
                    app.number_indexes[key] = worker
            worker.join(NUMBER_INDEX_WAIT)
            if worker.is_alive():
                raise ApiError(503, "The TV station index is still building. Save the lineup again shortly.")
        return lid

    def h_gracenote_tv_lineups(self):
        countries = self._countries(None)
        if not countries:
            raise bad_request("set the Auto-match region in Settings first")
        return {"lineups": lazy("app.guide.gracenote").tv_lineups(self._cdvr_url(), countries)}

    def h_lineup_update(self, lineup_id):
        body = self._body_object()
        stored = find_lineup(self.app.store.get(), lineup_id).get("number_lineup") or ""
        number_lineup = self._number_lineup(body, stored) if "number_lineup" in body else ""

        def mutate(cfg):
            lineup = find_lineup(cfg, lineup_id)
            clash_before = lineup_source_clashes(cfg, lineup)   # a pre-existing clash stays editable
            if "name" in body:
                if not isinstance(body["name"], str) or not body["name"].strip():
                    raise bad_request("name is required")
                lineup["name"] = body["name"].strip()
            if "channels" in body:
                lineup["channels"] = body["channels"]
            if "guide" in body:
                lineup["guide"] = body["guide"]
            if "enabled" in body:
                if not isinstance(body["enabled"], bool):
                    raise bad_request("enabled must be true or false")
                lineup["enabled"] = body["enabled"]
            if "sort" in body:
                if body["sort"] not in configmod.LINEUP_SORTS:
                    raise bad_request("sort must be one of " + ", ".join(configmod.LINEUP_SORTS))
                lineup["sort"] = body["sort"]
            if "start_number" in body:
                sn = body["start_number"]
                if sn in (None, ""):
                    lineup["start_number"] = None
                else:
                    try:
                        lineup["start_number"] = int(str(sn).strip())
                    except ValueError:
                        raise bad_request("start number must be a whole number")
            if "number_lineup" in body:
                lineup["number_lineup"] = number_lineup
                if not number_lineup:
                    lineup["number_lineup_name"] = ""
            if "number_lineup_name" in body and lineup.get("number_lineup"):
                lineup["number_lineup_name"] = self._tv_name(body)
            if "block_start" in body:
                bs = body["block_start"]
                if bs not in (None, "") and not (str(bs).strip().isascii() and str(bs).strip().isdecimal()
                                                and len(str(bs).strip()) <= 9):
                    raise bad_request("block start must be a whole number")
                lineup["block_start"] = None if bs in (None, "") else (int(str(bs).strip()) or None)   # 0: the default
            if "tuner_numbers" in body:
                if not isinstance(body["tuner_numbers"], bool):
                    raise bad_request("tuner_numbers must be true or false")
                lineup["tuner_numbers"] = body["tuner_numbers"]
            if "direct_hls" in body:
                if not isinstance(body["direct_hls"], bool):
                    raise bad_request("direct_hls must be true or false")
                lineup["direct_hls"] = body["direct_hls"]
            new_clashes = lineup_source_clashes(cfg, lineup) - clash_before
            if new_clashes:
                clash = sorted(new_clashes)[0]
                raise bad_request("lineup %s would share Channels DVR source %s with lineup %s; "
                                  "delete one lineup and recreate it under another id"
                                  % (lineup["id"], clash[0], clash[1]))
            return lineup
        return rename_groups(copy.deepcopy(self.app.store.update(mutate)), self._group_label())

    def h_lineup_delete(self, lineup_id):
        cfg = self.app.store.get()
        lineup = find_lineup(cfg, lineup_id)     # 404 before anything is touched
        opted = [dest for dest in ("jellyfin", "emby") if dest in lineup]
        # Mutate the config first, then hand the remote cleanup to each opted dest's
        # syncer as owed-gone work. Holding a syncer lock across connector.remove()
        # (and, transitively, the connector's own VOD lock) made a delete wait on
        # unrelated in-flight sync/VOD work and on a slow dest server; instead the
        # delete returns as soon as the config write lands and the _gone markers are
        # seeded — the next background pass rechecks the lineup under its lock, sees
        # it gone, and removes its tuner/guide (a failure stays owed and retries).
        # Seeding itself takes only the syncer's state lock (never the operation lock a
        # pass holds), so it lands at once; a pass already running rechecks the lineup
        # under its lock before provisioning, sees it gone, and stops.
        def mutate(c):
            find_lineup(c, lineup_id)
            c["lineups"] = [l for l in c["lineups"] if l["id"] != lineup_id]
        # Grants first: if either write fails the lineup is still listed and the delete can be tried again, at worst
        # with fewer people seeing it. The other order could leave grants a new lineup of the same name would inherit.
        self._users_call(self.app.users.drop_lineup, lineup_id)
        self.app.invites.drop_lineup(lineup_id)
        self.app.store.update(mutate)
        for dest in opted:
            syncer = getattr(self.app, dest + "_live", None)
            if syncer is None:
                continue    # no syncer running for this dest: nothing to seed (see _live())
            try:
                syncer.seed_gone(lineup_id)
            except Exception:  # noqa: BLE001 - seeding must never block (or undo) the delete
                log.warning("could not seed the %s live cleanup for deleted lineup %s; "
                            "its next pass will still sweep it", dest, lineup_id, exc_info=True)
                continue
            # Caveat: the _gone sweep only runs while that dest's live gate is on
            # (a gate-off pass is a pause that keeps pending cleanups). The marker is
            # persisted, so turning the gate back on sweeps the deferred removal then.
            syncer.request()
        return {"deleted": lineup_id}

    # ------------------------------------------------------------ Channels DVR source per lineup
    def _dvr(self):
        """(module, syncer). The syncer is made on first use when main did not create one (tests).
        Double-checked under a dedicated lock: two first-use requests racing could otherwise
        each make a syncer and one would be orphaned (its lock/threads half-started)."""
        module = lazy("app.channels_dvr")
        if self.app.dvr is None:
            with self.app._dvr_lock:
                if self.app.dvr is None:
                    self.app.dvr = module.Syncer(self.app.store, start=False, m3u_func=self.app.lineup_m3u,
                                                 on_pushed=self.app.drop_dvr_devices)
        return module, self.app.dvr

    def _dvr_call(self, func, *args):
        module = lazy("app.channels_dvr")
        try:
            return func(*args)
        except module.DvrError as exc:
            raise ApiError(exc.status, exc.message)

    def h_lineup_dvr_status(self, lineup_id):
        module, syncer = self._dvr()
        cfg = self.app.store.get()
        lineup = find_lineup(cfg, lineup_id)
        out = {"key": module.source_key(lineup_id), "dvr": copy.deepcopy(lineup.get("dvr")),
               "last_sync": syncer.last_result(lineup_id),
               "guide_refresh_error": syncer.guide_refresh_error(lineup_id),
               "defaults": self._dvr_call(module.defaults, cfg, lineup_id),
               "dvr_url_set": bool((cfg["channels_dvr"].get("url") or "").strip()),
               "dvr_off": cfg["channels_dvr"].get("enabled", True) is False,
               "base_url_set": bool((cfg["server"].get("base_url") or "").strip()),
               "in_dvr": False, "source": None, "error": ""}
        if out["dvr_url_set"] and not out["dvr_off"]:
            out.update(self._dvr_call(module.status, cfg, lineup_id))
        return out

    def h_lineup_dvr_add(self, lineup_id):
        body = self._body_object()
        _module, syncer = self._dvr()
        find_lineup(self.app.store.get(), lineup_id)
        return self._dvr_call(syncer.add, lineup_id, body)

    # ------------------------------------------------------------ Channel collections (app/dvr_collections.py)
    def _lineup_groups(self, cfg, lineup_id):
        """Group name -> channel count in the lineup's playlist (groups with no name left out), the TV lineup's
        group among them (output.tv_group: the channels numbered from it)."""
        output = lazy("app.guide.output")
        return collections.Counter(g for _ch, names in output.grouped(cfg, lineup_id) for g in names)

    def h_lineup_collections(self, lineup_id):
        """The lineup's groups (from its playlist, plus any switched on that has no channels now) with counts, whether
        each is switched on here and in another lineup in Channels DVR, and the collection coax writes it to."""
        _module, syncer = self._dvr()
        cfg = self.app.store.get()
        lineup = find_lineup(cfg, lineup_id)
        counts = self._lineup_groups(cfg, lineup_id)
        on = set(lineup.get("collections") or [])
        elsewhere = {g for l in cfg.get("lineups") or [] if l.get("id") != lineup_id and l.get("dvr")
                     for g in l.get("collections") or []}
        records, label = cfg.get("dvr_collections") or {}, self._group_label()
        groups = []
        for name in sorted(set(counts) | on, key=lambda n: n.casefold()):
            rec = records.get(name)
            groups.append({"name": label(name), "count": counts.get(name, 0), "on": name in on,
                           "elsewhere": name in elsewhere, "mode": rec.get("mode") if rec else None,
                           "separate": bool(rec and rec.get("separate")),
                           "target": label(rec.get("name") or ("%s (coax)" % name if rec.get("separate") else name))
                           if rec else None})
        return {"groups": groups, "all": bool(lineup.get("collections_all")),
                "in_dvr": bool(lineup.get("dvr")), "error": syncer.collections_error(lineup_id),
                "syncing": syncer.busy()}

    def h_lineup_collection_set(self, lineup_id):
        body = self._body_object()
        if "all" in body:   # every group, new ones too; the groups switched off by hand stay off
            return self._lineup_collections_all(lineup_id, body["all"])
        name, on, clash = body.get("group"), body.get("on"), body.get("clash")
        if not isinstance(name, str) or not name.strip():
            raise bad_request("group must be a group name")
        if not isinstance(on, bool):
            raise bad_request("on must be true or false")
        if clash not in (None, "shared", "mine"):
            raise bad_request("clash must be shared or mine")
        name = self._collection_group()(name)
        module, syncer = self._dvr()
        with syncer.collections_lock:   # never between a collections pass's read of the config and its writes
            return self._lineup_collection_set(module, lineup_id, name, on, clash)

    def _lineup_collections_all(self, lineup_id, on):
        if not isinstance(on, bool):
            raise bad_request("all must be true or false")
        module, syncer = self._dvr()
        with syncer.collections_lock:
            if on and not find_lineup(self.app.store.get(), lineup_id).get("dvr"):
                raise bad_request("add the lineup to Channels DVR first")

            def mutate(c):
                find_lineup(c, lineup_id)["collections_all"] = on
            self.app.store.update(mutate)
            if on:
                self._dvr_call(lazy("app.dvr_collections").import_all, self.app.store)
            return self.h_lineup_collections(lineup_id)

    def _lineup_collection_set(self, module, lineup_id, name, on, clash):
        cfg = self.app.store.get()
        lineup = find_lineup(cfg, lineup_id)
        if on and not lineup.get("dvr"):
            raise bad_request("add the lineup to Channels DVR first")
        if on and name not in (lineup.get("collections") or []) and name not in self._lineup_groups(cfg, lineup_id):
            raise bad_request("%s is not a group of this lineup" % self._group_label()(name))
        rec = None
        colls = lazy("app.dvr_collections")
        if on and name not in (cfg.get("dvr_collections") or {}):
            self._dvr_call(module.dvr_url, cfg)
            try:
                rec = self._dvr_call(colls.new_record, cfg, name, clash)
            except colls.Clash as exc:
                theirs = exc.collection
                shown = self._group_label()(theirs.get("name") or name)
                raise ApiError(409, "Channels DVR already has a collection named %s" % shown,
                               {"clash": {"name": shown, "items": len(theirs.get("items") or [])}})

        def mutate(c):
            target = find_lineup(c, lineup_id)
            groups = [g for g in target.get("collections") or [] if g != name]
            if on:
                groups.append(name)
            target["collections"] = groups
            off = [g for g in target.get("collections_off") or [] if g != name]
            if not on and target.get("collections_all"):
                off.append(name)   # importing every group: this one stays off until it is switched on again
            target["collections_off"] = off
            if rec is not None:
                c.setdefault("dvr_collections", {})[name] = rec
        try:
            self.app.store.update(mutate)
        except Exception:
            if rec is not None and rec.get("mode") == "mine":   # made just now and recorded nowhere: take it back
                try:
                    module._call(cfg, "DELETE", "%s/%s" % (colls.PATH, rec["slug"]), missing_ok=True)
                except module.DvrError:
                    log.warning("could not delete the unrecorded Channel collection %s", rec["slug"])
            raise
        return self.h_lineup_collections(lineup_id)

    def h_collection_mode(self):
        body = self._body_object()
        group, mode = body.get("group"), body.get("mode")
        if mode not in ("shared", "mine"):
            raise bad_request("mode must be shared or mine")
        name = self._collection_group()(group) if isinstance(group, str) else None
        module, syncer = self._dvr()
        with syncer.collections_lock:
            cfg = self.app.store.get()
            if name not in (cfg.get("dvr_collections") or {}):
                raise not_found("no Channel collection for group %r" % (group,))
            colls = lazy("app.dvr_collections")
            self._dvr_call(module.dvr_url, cfg)
            rec = self._dvr_call(colls.change_mode, cfg, self.app.store, colls.state_path(self.app.store), name, mode)
        return {"group": group, "record": dict(rec, name=self._group_label()(rec["name"])) if rec.get("name") else rec}

    def h_lineup_dvr_sync(self, lineup_id):
        module, syncer = self._dvr()
        cfg = self.app.store.get()
        find_lineup(cfg, lineup_id)
        self._dvr_call(module.require_on, cfg)
        result = syncer.sync_now(lineup_id)
        if result and not result.get("ok"):
            raise ApiError(502, result.get("error") or "Channels DVR sync failed")
        return result

    # ------------------------------------------------------------ Jellyfin/Emby live TV per lineup (app/livetv.py)

    def _live(self, dest):
        """(connector, syncer) for a live dest. The syncer is made on first use when main did not create one.
        Double-checked under a dedicated lock (the _dvr pattern): two first-use requests racing
        could otherwise each make and register a syncer, orphaning one with its thread running."""
        connector = getattr(self.app, dest, None)
        if connector is None:
            raise ApiError(503, "%s live TV is not running" % ondemand.LABELS[dest])
        syncer = getattr(self.app, dest + "_live", None)
        if syncer is None:
            with self.app._live_lock:
                syncer = getattr(self.app, dest + "_live", None)
                if syncer is None:
                    # main.start_live_sync's pattern (started thread + registered listener): start=False with no
                    # register() left request() waking nobody when main's start failed, so "Sync live now"
                    # answered {"requested": true} and nothing ever ran.
                    livetv_mod = lazy("app.livetv")
                    syncer = livetv_mod.LiveSyncer(
                        self.app.store, dest, connector,
                        prog_sync=livetv_mod.make_prog_sync(lambda: getattr(self.app, "browser", None),
                                                            self.app.store.get)).register()
                    setattr(self.app, dest + "_live", syncer)
        return connector, syncer

    def _live_call(self, func, *args):
        from app.jellyfin import JellyfinError
        try:
            return func(*args)
        except JellyfinError as exc:
            if exc.status == 404:
                raise ApiError(404, str(exc))
            if exc.status == 400 or exc.status in (401, 403):
                raise ApiError(400, str(exc))    # 401/403 keep the connector's (classified) message at 400
            raise ApiError(502, str(exc))

    def _live_overlap(self, cfg, dest, lineup_id):
        """Channel ids this lineup shares with another lineup opted into the same dest (guide matching goes
        ambiguous there; the UI warns, never blocks)."""
        livetv = lazy("app.guide.livetv")
        mine = next((l for l in cfg.get("lineups") or [] if l.get("id") == lineup_id), None)
        if mine is None:
            return []
        others = set()
        # Presence-based (like summary()'s opted reporting): a gate-off dest still warns.
        for other in (l for l in cfg.get("lineups") or [] if livetv.DEST_BLOCKS[dest] in l):
            if other.get("id") != lineup_id:
                others.update(str(c) for c in other.get("channels") or [])
        return sorted((c for c in mine.get("channels") or [] if str(c) in others), key=str)

    def _live_status(self, dest, lineup_id):
        connector, syncer = self._live(dest)
        cfg = self.app.store.get()
        lineup = find_lineup(cfg, lineup_id)
        settings = cfg.get(dest) or {}
        out = {"dest": dest, dest: copy.deepcopy(lineup.get(dest)),
               "last_sync": syncer.last_result(lineup_id),
               "live_enabled": lazy("app.livetv").live_on(cfg, dest),
               "dest_url_set": bool((settings.get("url") or "").strip()),
               "base_url_set": bool((cfg["server"].get("base_url") or "").strip()),
               "overlap": self._live_overlap(cfg, dest, lineup_id),
               "in_server": False, "tuner_id": "", "guide_id": "", "programmes_at": None,
               "shadowed": False, "error": ""}
        # Only a lineup that could actually be live on the dest merits the remote
        # GET /System/Configuration/livetv: the gate must be on AND the lineup must
        # have a dest block or a recorded tuner/guide id. Every other card answers
        # from local state alone (in_server False, no recorded ids) — the shape the
        # UI already renders for an unprovisioned lineup, and no remote call a slow
        # or down dest server can stall. (A queued-but-unprovisioned lineup — block
        # present, nothing recorded yet — reports queued/off here, as before.)
        # The connector's own whole-record reading (ids + their destination together):
        # mixing block/state ids here could merit a remote call for ids the current
        # destination does not hold (or skip one it does).
        recorded_ids = connector.live_recorded_ids(cfg, lineup_id) \
            if hasattr(connector, "live_recorded_ids") else ("", "")
        recorded = bool(recorded_ids[0] or recorded_ids[1])
        has_block = dest in lineup
        if out["live_enabled"] and out["dest_url_set"] and (has_block or recorded) \
                and hasattr(connector, "live_status"):
            out.update(self._live_call(connector.live_status, lineup_id))
        return out

    def _live_add(self, dest, lineup_id):
        """Queue this lineup for live provisioning and return at once: the background
        pass (debounced config change / ``request()`` wake) does the XMLTV rebuild and
        the dest calls, so a slow guide or server never stalls this POST. The response
        is ``{"queued": True, "overlap": [...]}``; progress and failures land in the
        lineup's live status (``last_sync``) like any other pass."""
        self._body_object()
        _connector, syncer = self._live(dest)
        cfg = self.app.store.get()
        find_lineup(cfg, lineup_id)
        if not lazy("app.livetv").live_on(cfg, dest):
            raise ApiError(400, "%s live TV is switched off in Settings, Outputs" % ondemand.LABELS[dest])
        # Preflight the two addresses provisioning cannot work without (the card disables
        # Add in exactly these states): opting in first would leave the lineup queued
        # behind a background pass that can only fail, over and over.
        if not ((cfg.get(dest) or {}).get("url") or "").strip():
            raise ApiError(400, "%s live TV needs its URL set in Settings, Outputs first"
                           % ondemand.LABELS[dest])
        if not (((cfg.get("server") or {}).get("base_url") or "").strip()):
            raise ApiError(400, "coax's base URL must be set in Settings, General first")
        token_of = getattr(_connector, "access_token", None)
        if token_of is not None and not token_of(cfg.get(dest) or {}):
            raise ApiError(400, "%s live TV needs its API key set in Settings, Outputs first"
                           % ondemand.LABELS[dest])
        # The opt-in block is what makes the lineup visible to background passes
        # (dest_lineups); queueing alone never provisions a lineup that has none,
        # because the connector only writes the block (with its recorded ids) as
        # part of provisioning itself. Write the empty block here, through the
        # store, so the queued pass can see and provision the lineup.
        block_key = lazy("app.guide.livetv").DEST_BLOCKS[dest]

        def _opt_in(c):
            lu = next((l for l in c.get("lineups") or [] if l.get("id") == lineup_id), None)
            if lu is not None and block_key not in lu:
                # Stamped at opt-in: incarnation checks (provision guards, remove
                # mirror) distinguish this block from a later recreation's {}.
                lu[block_key] = {"added_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        self.app.store.update(_opt_in)
        find_lineup(self.app.store.get(), lineup_id)   # deleted again mid-Add: 404, never queued
        syncer.queue(lineup_id)
        return {"queued": True,
                "overlap": self._live_overlap(self.app.store.get(), dest, lineup_id)}

    def _live_sync(self, dest, lineup_id):
        _connector, syncer = self._live(dest)
        cfg = self.app.store.get()
        find_lineup(cfg, lineup_id)
        if not lazy("app.livetv").live_on(cfg, dest):
            raise ApiError(400, "%s live TV is switched off in Settings, Outputs" % ondemand.LABELS[dest])
        lineup = find_lineup(cfg, lineup_id)
        if lazy("app.guide.livetv").DEST_BLOCKS[dest] not in lineup:
            raise ApiError(400, "this lineup is not in %s live TV" % ondemand.LABELS[dest])
        result = self._live_call(syncer.sync_now, lineup_id)
        if result is None:
            raise ApiError(409, "the lineup changed during the sync; retry")
        if result and not result.get("ok"):
            if "changed during" in str(result.get("error") or "") or \
                    "switched off during" in str(result.get("error") or ""):
                raise ApiError(409, "the lineup changed during the sync; retry")
            raise ApiError(502, result.get("error") or "%s live sync failed" % ondemand.LABELS[dest])
        return result

    def _live_remove(self, dest, lineup_id):
        connector, syncer = self._live(dest)
        # The sync lock orders this removal against automatic passes: a pass that captured the
        # lineup before the block was cleared waits, then rechecks and skips provisioning.
        with syncer.lock:
            cfg = self.app.store.get()
            lineup = find_lineup(cfg, lineup_id)
            state_entry = ((getattr(connector, "state", {}) or {}).get("livetv") or {}).get(lineup_id) or {}
            if dest not in lineup and not (state_entry.get("tuner_id") or state_entry.get("guide_id")):
                raise bad_request("this lineup is not in %s live TV" % ondemand.LABELS[dest])
            result = self._live_call(connector.remove, lineup_id)
            syncer.forget(lineup_id)
            return result

    def _live_sync_all(self, dest):
        _connector, syncer = self._live(dest)
        if not lazy("app.livetv").live_on(self.app.store.get(), dest):
            raise ApiError(400, "%s live TV is switched off in Settings, Outputs" % ondemand.LABELS[dest])
        syncer.request()
        return {"requested": True}

    def h_lineup_jellyfin_status(self, lineup_id):
        return self._live_status("jellyfin", lineup_id)

    def h_lineup_jellyfin_add(self, lineup_id):
        return self._live_add("jellyfin", lineup_id)

    def h_lineup_jellyfin_sync(self, lineup_id):
        return self._live_sync("jellyfin", lineup_id)

    def h_lineup_jellyfin_remove(self, lineup_id):
        return self._live_remove("jellyfin", lineup_id)

    def h_lineup_emby_status(self, lineup_id):
        return self._live_status("emby", lineup_id)

    def h_lineup_emby_add(self, lineup_id):
        return self._live_add("emby", lineup_id)

    def h_lineup_emby_sync(self, lineup_id):
        return self._live_sync("emby", lineup_id)

    def h_lineup_emby_remove(self, lineup_id):
        return self._live_remove("emby", lineup_id)

    def h_jellyfin_live_sync(self):
        return self._live_sync_all("jellyfin")

    def h_emby_live_sync(self):
        return self._live_sync_all("emby")

    # ------------------------------------------------------------ config backups
    def h_backups(self):
        snapshots = lazy("app.snapshots")
        return {"settings": snapshots.settings(self.app.store.get()), "backups": snapshots.list_backups(self.app.store),
                "now": time.strftime("%Y-%m-%d %H:%M"), "timezone": time.strftime("%Z")}

    def h_backup_create(self):
        return lazy("app.snapshots").create(self.app.store, "manual")

    def h_backup_restore(self, name):
        try:
            plex = getattr(self.app, "plex", None)
            views = getattr(plex, "views", None) if plex is not None else None
            writers = {"plex-viewstate.json": views.restore} if hasattr(views, "restore") else None
            before = {u["id"] for u in self.app.users.detail()}
            result = lazy("app.snapshots").restore(self.app.store, name, on_data_restored=self._reload_health,
                                                    writers=writers, lock=getattr(self.app.health, "lock", None),
                                                    users=self.app.users, sessions=self.app.sessions,
                                                    devices=self.app.devices)
            if "users.json" in result["files"]:
                # The backup's users came after the listener ran: they can grant lineups this config does not have.
                known = {lu["id"] for lu in self.app.store.get()["lineups"]}
                for lineup_id in {i for u in self.app.users.detail() if u["grants"]["lineups"] != "all"
                                  for i in u["grants"]["lineups"]} - known:
                    self.app.users.drop_lineup(lineup_id)
                    self.app.invites.drop_lineup(lineup_id)
                for row in self.app.invites.list():   # a maker the backup removed, blocked or demoted
                    if not self._invite_maker_ok(row):
                        self.app.invites.drop_maker(row["made_by"])
                # Not only the users of a moment ago: a removed users.json leaves its devices and sessions behind.
                with self.app.sessions.lock:
                    held = {v.get("user") for v in self.app.sessions.items.values()}
                with self.app.devices.lock:
                    held |= {v.get(k) for v in self.app.devices.items.values() for k in ("user", "linked_by")}
                for uid in (held | before) - {u["id"] for u in self.app.users.detail()} - {None, ""}:
                    self._sign_out(uid)
                lazy("app.main").reown_recordings(self.app.store.data_dir, self.app.recorders.store)
            self.app.forget_suggestions()
            self.app.relimit()
            return result
        except FileNotFoundError:
            raise not_found("no backup named %s" % name)
        except (ValueError, configmod.ConfigError) as exc:
            raise bad_request("cannot restore %s: %s" % (name, exc))

    def h_backup_download(self, name):
        try:
            data = lazy("app.snapshots").read(self.app.store, name)
        except (FileNotFoundError, ValueError):
            raise not_found("no backup named %s" % name)
        ctype = "application/gzip" if name.endswith(".tar.gz") else "application/json"
        self._send_bytes(200, data, ctype, {"Content-Disposition": 'attachment; filename="%s"' % name,
                                                         "Cache-Control": "no-store"})

    def _reload_health(self):
        if self.app.health is not None:
            # Constructed under the lock (restore holds it too): no problem() can land between
            # the read and the swap and be silently overwritten by it.
            with self.app.health.lock:
                fresh = type(self.app.health)(self.app.store, self.app.store.data_dir)
                self.app.health.feeds, self.app.health.notes, self.app.health.pending = fresh.feeds, fresh.notes, {}

    def h_backup_delete(self, name):
        try:
            lazy("app.snapshots").delete(self.app.store, name)
        except (FileNotFoundError, ValueError):
            raise not_found("no backup named %s" % name)
        return {"deleted": name}

    # ------------------------------------------------------------ network
    _net = {"at": 0.0, "data": None}
    _net_lock = threading.Lock()

    def _feed_health(self):
        if self.app.health is None:
            raise ApiError(503, "feed health is not running")
        return self.app.health

    def _note_keep(self):
        """(profile id, what tells whether this request may see a note). Looked up now: the second is asked under the
        health lock."""
        manager = authmod.role_at_least(self.role, "manager")
        account, profile = self._me_records()
        me = profile["id"] or account["id"]
        cut = set(profile.get("cut") or []) if self._filtered() else set()   # as _hidden_recording

        def keep(note):
            to = note.get("to", "managers")
            if to == "managers":
                return manager
            return to == "all" or (to == {"profile": me} and str(note.get("uid")) not in cut)
        return me, keep

    def _named_notes(self, found):
        """_named for FeedHealth's list, but a message keeps its text: it was written for everyone to read."""
        named = self._named(found)
        logins = lazy("app.guide").Logins(self.app.store.get())
        for note, raw in zip(named["items"], found["items"]):
            if raw.get("kind") == "message" and not logins.shown_in(raw["text"]):   # the login of a provider added since
                note["text"] = raw["text"]
        return named

    def h_notes(self):
        return self._named_notes(self._feed_health().list(*self._note_keep()))

    def h_notes_read(self):
        return self._named_notes(self._feed_health().mark_read(*self._note_keep()))

    def h_notes_clear(self):
        return self._named_notes(self._feed_health().clear(*self._note_keep()))

    def h_note_dismiss(self, note_id):
        try:
            return self._named_notes(self._feed_health().dismiss(note_id, *self._note_keep()))
        except KeyError:
            raise not_found("no notification %s" % note_id)

    def h_note_undo(self, note_id):
        try:
            return self._named(self._feed_health().undo(note_id, self._note_keep()[0]))
        except ValueError as exc:
            raise ApiError(409, str(exc))
        except KeyError:
            raise not_found("nothing to undo for notification %s" % note_id)

    def h_note_send(self):
        """An admin's message to everyone, with a button to a channel if one is named."""
        body = self._body_object(limit=64 * 1024)   # read before any refusal
        health = self._feed_health()
        text, uid = body.get("text"), body.get("channel")
        text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\t", " ").strip() if isinstance(text, str) else ""
        if len(text) > MESSAGE_MAX or any(c != "\n" and unicodedata.category(c) in ("Cc", "Cs") for c in text) \
                or all(unicodedata.category(c)[0] in "CZ" for c in text):   # nothing to see: it would pop up blank
            raise bad_request("a message is 1 to %d characters of plain text" % MESSAGE_MAX)
        if lazy("app.guide").Logins(self.app.store.get()).shown_in(text):
            raise bad_request("the message has a provider's login in it, and everyone could read it")
        pvr = lazy("app.pvr")
        # Not a game channel: its number is another game's before the message is gone.
        if uid is not None and (type(uid) is not int or uid > pvr.GAME_UID_BASE or
                                pvr.listed_channel(self.app.store.get(), uid, lazy("app.guide.output")) is None):
            raise bad_request("unknown channel")
        health.note("message", "", text, to="all", popup=True, uid=uid)
        self._audit("message_sent", channel=uid)
        return self.h_notes()

    def h_note_delete(self, note_id):
        try:
            self._feed_health().remove(note_id)
        except KeyError:
            raise not_found("no message %s" % note_id)
        return self.h_notes()

    def _client_notes(self, found):
        """FeedHealth's list as an app gets it, with what this request may do about each."""
        manager = authmod.role_at_least(self.role, "manager")
        cfg, items = self.app.store.get(), []
        for note in self._named_notes(found)["items"]:
            watch, uid = None, note.get("uid")
            if note.get("kind") == "message" and uid is not None:
                channel = lazy("app.pvr").listed_channel(cfg, uid, lazy("app.guide.output"))
                if channel and not (self._filtered() and not self._may_play(uid)):
                    watch = self._named({"name": channel[1], "uid": uid})["name"]
            items.append(clientapi.notification(note, manager, watch))
        return {"unread": found["unread"], "items": items}

    def h_client_notes(self):
        return self._client_notes(self._feed_health().list(*self._note_keep()))

    def h_client_notes_read(self):
        ids = self._body_object(limit=64 * 1024).get("ids")
        if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids):
            raise bad_request("ids is a list of notification ids")
        return self._client_notes(self._feed_health().mark_read(*self._note_keep(), ids))

    def h_client_notes_clear(self):
        return self._client_notes(self._feed_health().clear(*self._note_keep()))

    def h_client_note_dismiss(self, note_id):
        try:
            return self._client_notes(self._feed_health().dismiss(note_id, *self._note_keep()))
        except KeyError:
            raise not_found("no notification %s" % note_id)

    def h_client_note_undo(self, note_id):
        if not any(n["id"] == note_id for n in self._feed_health().list(*self._note_keep())["items"]):
            raise not_found("no notification %s" % note_id)
        self.h_note_undo(note_id)   # the same 404 and 409 as the bell's
        return self.h_client_notes()

    def h_version(self):
        from app import VERSION
        return {"version": VERSION}

    def h_plex_status(self):
        """The Plex server's health, plus `account`: whether a Connect to Plex sign-in is kept (the guide reads with
        it, with or without a Plex server)."""
        account = bool(lazy("app.guide.plexguide").account_token())
        if not configmod.plex_available():
            return {"enabled": False, "available": False, "running": False, "account": account,
                    "reason": "Plex is off: set PLEX=1 for coax and the coax-plex container"}
        plex = self.app.plex
        if plex is None:
            enabled = bool((self.app.store.get().get("plex") or {}).get("enabled"))
            return {"enabled": enabled, "running": False, "account": account,
                    "reason": "the Plex server did not start (see the log)" if enabled else "switched off in Settings"}
        return dict(plex.status(), account=account)

    # Connect to Plex is the one Plex sign-in (app.guide.plexaccount): it works without a Plex server, is kept for
    # the guide, and sets up the Plex server when coax serves one.
    def h_plex_connect(self):
        """Connect to Plex: a plex.tv sign-in for the browser to open ({pin_id, auth_url})."""
        from app.plexserver import connect
        try:
            return self.app.plex_account.start()
        except connect.ConnectError as exc:
            raise ApiError(502, str(exc))

    def h_plex_connect_poll(self, pin_id):
        """The sign-in's progress: {state: waiting|done|error, message}. Once signed in, this call keeps the token,
        asks for a guide refresh and sets up the sidecar (claim, name, control libraries) where there is one."""
        return self.app.plex_account.poll(pin_id)

    def h_plex_disconnect(self):
        """Disconnect from Plex: the kept sign-in is forgotten, and where coax serves a Plex server, Coax's device
        leaves the plex.tv account (deleted with the sidecar's own token) and coax stops serving until the next
        Connect. {message}.
        Without the Plex server: a sidecar claimed earlier is only put aside (_plex_leave_sidecar), its device
        stays in the account and the message says so; 409 when there was no sign-in and no sidecar; 500 when the
        sidecar could not be put aside.
        With it: "Signed out of Plex." when there was a sign-in but no sidecar, 502 when there was neither; 502
        when plex.tv could not be asked (after a kept sign-in the message says it was forgotten and Coax is still
        in the account)."""
        from app.plexserver import connect
        signed_in = bool(lazy("app.guide.plexguide").account_token())
        self.app.plex_account.sign_out()
        def put_aside(or_else):
            # The Plex server cannot be reached to take Coax out of the account: a sidecar claimed earlier is at
            # least no longer used. `or_else` when there was neither a sign-in nor such a sidecar.
            left = self._plex_leave_sidecar(signed_in)
            if not signed_in and not left:
                raise or_else
            said = ["Signed out of Plex."] if signed_in else []
            if left:
                said.append("The Plex server's own sign-in is no longer used; Coax stays listed in your Plex "
                            "account until you remove it there, or press Disconnect once the Plex server is "
                            "set up.")
            return {"message": " ".join(said)}

        if not configmod.plex_available() or self.app.plex is None:
            return put_aside(ApiError(409, "Plex is not connected"))
        try:
            return {"message": self.app.plex.connector.disconnect()}
        except connect.NoSidecar as exc:    # no identity URL, or no identity
            return put_aside(ApiError(502, str(exc)))
        except connect.ConnectError as exc:     # Coax is still in the account: say so
            raise ApiError(502, ("The Plex sign-in was forgotten, but Coax is still in your Plex account: %s" % exc)
                           if signed_in else str(exc))

    def _plex_leave_sidecar(self, signed_in=False):
        """Disconnect while coax serves no Plex server, or has no identity URL for it: a sidecar claimed earlier is
        marked disconnected, so the guide stops reading with its token and coax does not serve it until the next Connect. Its device cannot be
        taken out of the Plex account from here. True when there was such a sidecar. A marker that cannot be
        written is said (500): the guide would go on reading with the sidecar's token."""
        from app.plexserver import connect
        data_dir = self.app.store.data_dir
        try:
            identity = connect.claimed_identity(self.app.store.get().get("plex"), data_dir)
        except Exception:  # noqa: BLE001 - no identity to read: nothing to put aside
            log.exception("Plex: could not read the sidecar's identity")
            return False
        if identity is None or not identity.machine_id:
            return False
        try:
            connect.mark_disconnected(data_dir, identity.machine_id, listed=True)
        except OSError as exc:
            log.error("Plex: could not mark the sidecar disconnected: %s", exc)
            raise ApiError(500, "%she guide still reads with the Plex server's own sign-in: coax could not write "
                                "to its data folder (%s)."
                           % ("The Plex sign-in was forgotten, but t" if signed_in else "T",
                              exc.strerror or type(exc).__name__))
        log.info("Plex: Disconnect without a Plex server to ask: its sidecar is no longer used")
        return True

    # Jellyfin and Emby: one set of handlers, `dest` "jellyfin" or "emby" (app.jellyfin.Jellyfin serves both).
    def _media_server(self, dest):
        server = getattr(self.app, dest)
        if server is None:
            raise ApiError(503, "%s on demand is not running" % ondemand.LABELS[dest])
        return server

    def _media_status(self, dest):
        """The status line: switched on, reachable with the key (GET /System/Info), coax's libraries, files, the
        last sync and its error, plus the live TV summary (no HTTP)."""
        live_none = {"enabled": False, "lineups": [], "served": [], "last_sync": None, "error": "",
                     "syncing": False, "shadowed": False}
        if getattr(self.app, dest) is None:
            enabled = bool((self.app.store.get().get(dest) or {}).get("enabled"))
            return {"enabled": enabled, "reachable": False, "libraries": [], "files": 0, "last_sync": None,
                    "error": "%s on demand did not start (see the log)" % ondemand.LABELS[dest] if enabled else "",
                    "running": None, "live": live_none}
        out = getattr(self.app, dest).status()
        syncer = getattr(self.app, dest + "_live", None)
        try:
            if syncer is not None:
                out["live"] = syncer.summary()
            else:
                # No syncer running (its start failed, logged): derive the summary from
                # config presence/gate, as summary() itself does — never report live off
                # for opted-in lineups just because the thread failed to start.
                _cfg = self.app.store.get()
                _block = lazy("app.guide.livetv").DEST_BLOCKS[dest]
                _opted = [l["id"] for l in (_cfg.get("lineups") or []) if _block in l]
                _live_on = lazy("app.livetv").live_on(_cfg, dest)
                out["live"] = {"enabled": _live_on,
                               "lineups": _opted, "served": _opted, "last_sync": None,
                               "error": "live sync did not start (see the log)" if _live_on else "",
                               "syncing": False, "shadowed": False}
        except Exception:  # noqa: BLE001 - the live summary must never break the VOD status line
            log.exception("could not read the %s live summary", dest)
            out["live"] = live_none
        return out

    def _media_sync(self, dest):
        """Sync now: write the files and update the libraries in the background (the status line follows it)."""
        server = self._media_server(dest)
        if not (self.app.store.get().get(dest) or {}).get("enabled"):
            raise bad_request("switch %s on in Settings first" % ondemand.LABELS[dest])
        server.request()
        return {"requested": True}

    def _media_remove(self, dest):
        """Take coax out of the server (only with it switched off): delete the libraries whose paths are all under
        its folder, and coax's files in its folder."""
        from app.jellyfin import JellyfinError
        server = self._media_server(dest)
        if (self.app.store.get().get(dest) or {}).get("enabled"):
            raise bad_request("switch %s off in Settings and save first" % ondemand.LABELS[dest])
        try:
            return server.remove_all()
        except JellyfinError as exc:
            raise ApiError(502, str(exc))

    def h_jellyfin_status(self):
        return self._media_status("jellyfin")

    def h_jellyfin_sync(self):
        return self._media_sync("jellyfin")

    def _jellyfin(self):
        return self._media_server("jellyfin")

    def h_emby_status(self):
        return self._media_status("emby")

    def h_emby_sync(self):
        return self._media_sync("emby")

    def h_emby_check(self):
        """Folder check: does Emby see a file coax writes into its folder? {ok, message}."""
        return self._media_server("emby").check_folder()

    def h_emby_remove(self):
        return self._media_remove("emby")

    def h_jellyfin_connect(self):
        """Connect to Jellyfin with Quick Connect at body.url: {id, code}; the code is entered in a Jellyfin app."""
        from app import jellyfin as jellyfinmod
        body = self._body_object()
        try:
            return self._jellyfin().quick_connect(fix_url(str(body.get("url") or "")))
        except jellyfinmod.JellyfinError as exc:
            raise ApiError(502, str(exc))

    def h_jellyfin_connect_poll(self, sid):
        """{state: waiting|done|error, message, user}; when done, the token is kept in the Jellyfin settings."""
        return self._jellyfin().quick_connect_poll(sid)

    def h_jellyfin_disconnect(self):
        """Forget the Quick Connect token (an API key, if set, stays)."""
        return self._jellyfin().disconnect()

    def h_jellyfin_check(self):
        """Folder check: does Jellyfin see a file coax writes into its folder? {ok, message}."""
        return self._jellyfin().check_folder()

    def h_jellyfin_remove(self):
        """Take coax out of Jellyfin (only with Jellyfin switched off): delete the libraries whose paths are all
        under the Jellyfin folder, and everything in coax's folder."""
        return self._media_remove("jellyfin")

    def h_languages(self):
        return configmod.languages()

    def h_network(self):
        fresh = self.query.get("refresh") in ("1", "true")
        with Handler._net_lock:
            cached = Handler._net["data"]
            if cached and not fresh and time.time() - Handler._net["at"] < 600:
                return cached
        data = {"ip": None, "country": None, "region": None, "city": None, "checked_at": None, "error": None}
        try:
            import requests
            r = requests.get("https://ipinfo.io/json", timeout=8,
                             headers={"User-Agent": "coax", "Accept": "application/json"})
            r.raise_for_status()
            info = r.json()
            data["ip"] = info.get("ip")
            data["country"] = info.get("country")
            data["region"] = info.get("region") or None   # state or province where the country has them
            data["city"] = info.get("city") or None
        except Exception as exc:  # noqa: BLE001 - shown in the UI, never fatal
            data["error"] = "could not look up the public IP (%s)" % type(exc).__name__
        data["checked_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        with Handler._net_lock:
            Handler._net.update(at=time.time(), data=data)
        return data

    # ------------------------------------------------------------ status and log
    def h_status(self):
        cfg = self.app.store.get()
        sessions = []
        hub = self.app.hub
        if hub is not None:
            try:
                sessions = hub.status() or []
            except Exception as exc:  # noqa: BLE001
                log.warning("hub status failed: %s", exc)
        off = {p["id"] for p in cfg["providers"] if p.get("enabled", True) is False}
        shown = [c for c in cfg["channels"] if not switched_off(cfg, c, off)]
        client_plays = playing.join(self.app.playing.rows(), sessions)
        plays = []
        if self.app.vod_plays is not None:
            try:
                now = time.time()
                plays = [dict(p, seconds=round(max(0.0, now - p.pop("started")), 1))
                         for p in self.app.vod_plays.status()]
                transcoder = getattr(self.app.plex, "transcoder", None)
                for p in plays:
                    if p.get("converting") and transcoder is not None:
                        p["encoder"] = transcoder.encoder_of(p["client_ip"], "/vod/%s/%s/%s." % (
                            p["provider_id"], "e" if p["kind"] == "episode" else "m", p["item_id"]))
            except Exception as exc:  # noqa: BLE001
                log.warning("video on demand status failed: %s", exc)
        # Each viewer's host name and place, once a background lookup has answered (never waited for here).
        for s in sessions:
            for c in s.get("clients") or []:
                c.update(viewers.describe(c.get("ip")))
        # The people behind Channels DVR's connection, from its activity (browser watches have no DVR in between).
        watching = viewers.dvr_watchers(cfg, [l["id"] for l in cfg["lineups"]]) if sessions else {}
        for s in sessions:
            if s.get("kind") == "watch":
                continue
            if self._dvr_plays_itself(cfg, s):
                s["direct_play"] = True
            rows, named = [], False
            for cid in dict.fromkeys([s.get("channel_id"), *(c.get("channel_id") for c in s.get("clients") or [])]):
                seen = [c for c in s.get("clients") or [] if c.get("channel_id", s.get("channel_id")) == cid]
                if watching.get(cid) and not self._dvr_plays_itself(cfg, dict(s, channel_id=cid, clients=seen)):
                    # Channels DVR has one connection for all of its people on a channel; an app's or Plex's stays a row.
                    named, on = True, {"channel": seen[0]["channel"]} if seen and seen[0].get("channel") else {}
                    rows += [dict(w, **viewers.describe(w["ip"]), **on) for w in watching[cid]]
                    dvr = next((c for c in seen if lazy("app.hdhr")._from_dvr(cfg, c.get("ip"))), None) \
                        or next((c for c in seen if not c.get("app")), None)
                    seen = [c for c in seen if c is not dvr]
                rows += seen
            if named:
                s["watchers"] = rows
        direct = client_plays + self.app.drm.plays()
        for p in plays + direct:
            seen = viewers.describe(p.get("client_ip"))
            if seen:
                p.update(client_host=seen.get("host"), client_location=seen.get("location"))
        return self._named({
            "vod_plays": plays,
            "drm_plays": direct,
            "uptime": round(time.time() - self.app.started, 1),
            "hub_running": hub is not None,
            "sessions": sessions,
            "lines": line_usage(cfg, hub, sessions),
            "refresh": {pid: r for pid, r in self.app.refresh_status().items() if pid not in off},
            "channels": {"total": len(shown), "enabled": sum(1 for c in shown if c["enabled"])},
        })

    def h_log(self):
        since = parse_int(self.query.get("since"), "since", 0, 0)
        limit = parse_int(self.query.get("limit"), "limit", 500, 1, 10000)
        return self.app.log_buffer.tail(since, limit)

    def _household(self):
        """The names a report must not carry: every user's and profile's, but for "default", a word logs use."""
        return [name for u in self.app.users.detail() for name in [u["name"]] + [p["name"] for p in u["profiles"]]
                if name.casefold() != "default"]

    def h_report(self):
        """What a GitHub issue may carry: the log, and the screenshot's words the page sends, both scrubbed."""
        report = lazy("app.report")
        texts = self._body_object(limit=2_000_000).get("texts") or []
        if not isinstance(texts, list):
            raise ApiError(400, "texts must be a list")
        cfg = self.app.store.get()
        scrub = report.scrubber(cfg, self._household())
        return dict(self._report_setup(report, cfg), log=self._report_log(scrub), texts=[scrub(t) for t in texts])

    def _report_setup(self, report, cfg):
        from app import VERSION
        return {"version": VERSION, "providers": report.providers_line(cfg), "transcode": str(cfg.get("transcode") or "off")}

    def _report_log(self, scrub):
        return "".join("%s %-7s %s: %s\n" % (l["ts"], l["level"], l["name"], scrub(l["msg"]))
                       for l in self.app.log_buffer.tail(0, 3000)["lines"])

    def _reports_dir(self):
        return os.path.join(self.app.store.data_dir, "reports")

    def h_reports(self):
        return lazy("app.reports").listing(self._reports_dir())

    def h_reports_get(self, report_id):
        found = lazy("app.reports").get(self._reports_dir(), report_id)
        if found is None:
            raise not_found("no such report")
        return found

    def h_reports_posted(self, report_id):
        """A manager says it is on GitHub. Nothing of it is kept: no page would show it again."""
        self.h_reports_get(report_id)   # 404 for one that is not there
        self.h_reports_delete(report_id)

    def h_reports_delete(self, report_id):
        lazy("app.reports").delete(self._reports_dir(), report_id)
        self._send_no_content()

    def _client_report(self):
        """An app's report body and the cleaner for it. Lines are cleaned one by one, as the server's log is."""
        report, reports = lazy("app.report"), lazy("app.reports")
        body = self._body_object(limit=reports.BODY_BYTES)
        cfg = self.app.store.get()
        scrub = report.scrubber(cfg, self._household())
        try:
            def clean(value):
                return "\n".join(scrub(line) for line in value.split("\n"))

            out = {"log": clean(reports.text(body, "log", reports.LOG_CHARS))}
            # Words are cut only after cleaning, so no cut leaves half a secret for the cleaner to miss.
            for key, limit in (("what", 4000), ("app", 100), ("app_version", 100), ("device", 100)):
                value = reports.string(body, key)
                if len(value) > limit * 10:
                    raise ValueError("%s is too long" % key)
                out[key] = clean(value)[:limit]
            return body, out, cfg, scrub
        except ValueError as exc:
            raise bad_request(str(exc))

    def h_client_report_preview(self):
        out = self._client_report()[1]
        return {"what": out["what"], "log": out["log"]}

    def h_client_report(self):
        reports, report = lazy("app.reports"), lazy("app.report")
        body, out, cfg, scrub = self._client_report()
        try:
            out["screenshot"] = reports.picture(body)
        except ValueError as exc:
            raise bad_request(str(exc))
        for key in ("app", "app_version", "device"):   # one line in the public issue, and it @-mentions nobody
            out[key] = " ".join(out[key].replace("@", "").split())
        out.update(self._report_setup(report, cfg), server_log=self._report_log(scrub))
        try:
            return {"id": reports.save(self._reports_dir(), out, self.user or self.client_address[0])}
        except reports.Full as exc:
            raise ApiError(429, str(exc))

    def h_log_download(self):
        lines = self.app.log_buffer.tail(0, 0)["lines"]
        text = "".join("%s %-7s %s: %s\n" % (l["ts"], l["level"], l["name"], l["msg"]) for l in lines)
        name = "coax-log-%s.txt" % time.strftime("%Y%m%d-%H%M%S")
        self._send_bytes(200, text.encode("utf-8", "replace"), "text/plain; charset=utf-8",
                         {"Content-Disposition": 'attachment; filename="%s"' % name, "Cache-Control": "no-store"})


# ---------------------------------------------------------------- helpers outside the handler

def next_free_number(cfg):
    numbers = [number_value(c["number"]) for c in cfg["channels"] if c.get("number")]
    numbers = [n for n in numbers if n is not None]
    return str(int(max(numbers)) + 1) if numbers else "1"


def fallback_stream_urls(cfg, channel):
    """Stream URLs built with each provider's first line, used when no hub session exists."""
    providers = {p["id"]: p for p in cfg["providers"]}
    try:
        build = getattr(lazy("app.providers"), "stream_url", None) or lazy("app.providers.catalog").stream_url
    except (ApiError, AttributeError):
        return []
    urls = []
    for ref in lazy("app.providers.tuners").route(cfg, channel["streams"]):
        if ref.get("disabled"):
            continue
        provider = providers.get(ref["provider"])
        if not provider or not provider["lines"]:
            continue
        try:
            urls.append(build(provider, provider["lines"][0], ref["stream_id"]))
        except Exception as exc:  # noqa: BLE001
            log.warning("could not build URL for %s/%s: %s", ref["provider"], ref["stream_id"], exc)
    return urls


def switched_off(cfg, channel, off):
    """A channel hidden because of the on/off switches: every stream is on a provider switched off, or it is only in
    lineups switched off. off is the set of provider ids switched off."""
    if lazy("app.providers.tuners").all_off(cfg, channel.get("streams"), off):
        return True
    return configmod.lineups_off(cfg, channel)


def line_usage(cfg, hub, sessions):
    """Every line with used/max slots and which channels hold them.

    Shape: [{"provider", "provider_name", "line", "line_name", "used", "max", "channels": [{"id", "name"}]}].
    """
    held = collections.defaultdict(list)
    from_hub = False
    if hub is not None and callable(getattr(hub, "line_status", None)):
        try:
            for item in hub.line_status() or []:
                key = (item.get("provider_id"), item.get("line_id"))
                held[key] = [c if isinstance(c, dict) else {"id": c, "name": None}
                             for c in item.get("channels") or []]
            from_hub = True
        except Exception as exc:  # noqa: BLE001
            log.warning("hub line status failed: %s", exc)
    if not from_hub:
        for session in sessions or []:
            if isinstance(session, dict):
                key = (session.get("provider_id") or session.get("provider"),
                       session.get("line_id") or session.get("line"))
                held[key].append({"id": session.get("channel_id"),
                                  "name": session.get("channel_name") or session.get("channel")})
    out = []
    for provider in cfg["providers"]:
        for line in provider["lines"]:
            holders = held.get((provider["id"], line["id"]), [])
            if provider.get("enabled", True) is False and not holders:
                continue   # switched off: shown only while a stream that started before still holds the line
            out.append({"provider": provider["id"], "provider_name": provider["name"], "line": line["id"],
                        "line_name": line["name"], "max": line["max_streams"], "used": len(holders),
                        "channels": holders})
    return out


def forget_source_ids(source_id):
    """Remove a deleted XMLTV source's cached id list, so a later source that gets the same id never shows the
    old feed's channels in the Guide picker."""
    try:
        os.remove(lazy("app.guide.xmltv").ids_path(source_id))
    except FileNotFoundError:
        pass
    except Exception as exc:  # noqa: BLE001 - only a stale picker list is left behind
        log.warning("could not remove the cached ids of XMLTV source %s: %s", source_id, exc)


def wake_scheduler(guide=False):
    """Ask the scheduler to check now; guide=True also refreshes the guide."""
    try:
        scheduler = importlib.import_module("app.providers.scheduler")
        name = "request_guide" if guide else "wake"
        if callable(getattr(scheduler, name, None)):
            getattr(scheduler, name)()
    except Exception:  # noqa: BLE001 - the scheduler is optional
        pass


_XWORD = re.compile(r"[a-z0-9]+")


def _xwords(text):
    """Lowercase words of an XMLTV id or name, without provider prefixes like "US|" or "ENG|"."""
    text = re.sub(r"^\s*[A-Za-z.]{1,6}\s*\|\s*", "", text or "")
    return _XWORD.findall(text.lower())


_NOISE = {"hd", "fhd", "uhd", "4k", "sd", "us", "usa", "the", "tv", "channel", "package", "teams", "team"}


def search_xmltv_items(items, text, context=""):
    """Word search, best first.

    text:    what was typed. Every result shares at least one word with it; the whole phrase is not required.
    context: the channel's own name and group (e.g. "CBS BEARS CHICAGO IL NFL PACKAGE"). It never filters,
             it only ranks: among equal text matches, the entry sharing more words with the channel wins, so a
             channel from an NFL group leans to NFL entries and "CBS ... CHICAGO" leans to CBS Chicago.
             With no text, the context alone suggests matches.
    """
    words = [w for w in _xwords(text) if w]
    ctx = [w for w in _xwords(context) if w and w not in _NOISE and w not in words]

    def hit(w, hay):
        return w in hay or (len(w) >= 3 and any(h.startswith(w) for h in hay))

    phrase = " ".join(words)
    scored = []
    for item in items:
        hay = set(_xwords(item["id"])) | set(_xwords(item["name"]))
        th = sum(1 for w in words if hit(w, hay))
        ch = sum(1 for w in ctx if hit(w, hay))
        if (words and not th) or (not words and not ch):
            continue
        joined = " ".join(_xwords(item["name"]))
        scored.append((-th, -ch, 0 if phrase and phrase in joined else 1, len(item["name"]), item))
    scored.sort(key=lambda x: x[:4])
    return [x[4] for x in scored]


def load_xmltv_ids(data_dir, provider_id):
    """Normalize the cached XMLTV channel list to [{"id", "name"}]."""
    raw = None
    try:
        xmltv = importlib.import_module("app.guide.xmltv")
        for name in ("load_ids", "channel_ids", "ids"):
            func = getattr(xmltv, name, None)
            if callable(func):
                raw = func(provider_id)
                break
    except Exception as exc:  # noqa: BLE001 - fall back to the cache file
        log.debug("xmltv id helper unavailable: %s", exc)
    if raw is None:
        path = os.path.join(data_dir, "cache", "xmltv-ids-%s.json" % re.sub(r"[^A-Za-z0-9_-]", "_", provider_id))
        try:
            with open(path, "r", encoding="utf-8") as handle:
                raw = json.load(handle)
        except (OSError, ValueError):
            raw = []
    if isinstance(raw, dict):
        raw = raw.get("channels", raw.get("ids", raw))
    items = []
    if isinstance(raw, dict):
        for key, value in raw.items():
            name = value if isinstance(value, str) else (value or {}).get("name", "") if isinstance(value, dict) \
                else ", ".join(value) if isinstance(value, list) else ""
            items.append({"id": str(key), "name": name})
    else:
        for value in raw or []:
            if isinstance(value, dict) and value.get("id") is not None:
                name = value.get("name") or value.get("display_name") or value.get("names") or ""
                for one in (name if isinstance(name, list) else [name]) or [""]:
                    item = {"id": str(value["id"]), "name": str(one)}
                    if value.get("icon"):
                        item["icon"] = value["icon"]
                    items.append(item)
            elif isinstance(value, (list, tuple)) and value:
                items.append({"id": str(value[0]), "name": str(value[1]) if len(value) > 1 else ""})
            elif isinstance(value, str):
                items.append({"id": value, "name": ""})
    return items


def test_provider(provider):
    """Check that a provider answers. Uses the providers module when it offers a test, else a direct probe."""
    for module_name, func_name in (("app.providers", "test_connection"),
                                   ("app.providers.%s" % provider.get("type"), "test_connection"),
                                   ("app.providers.xtream", "account_info")):
        if func_name == "account_info" and provider.get("type") != "xtream":
            continue
        try:
            module = importlib.import_module(module_name)
        except Exception:  # noqa: BLE001
            continue
        func = getattr(module, func_name, None)
        if not callable(func):
            continue
        try:
            result = func(provider)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "message": redact(str(exc), provider)}
        if isinstance(result, dict):
            result = dict(result)
            result.setdefault("ok", True)
            if result.get("error"):
                result["error"] = redact(str(result["error"]), provider)
            result.setdefault("message", result.get("error") or ("" if result["ok"] else "failed"))
            return result
        return {"ok": bool(result), "message": "connected" if result else "no answer", "info": result}
    return probe_provider(provider)


def probe_provider(provider, timeout=15):
    headers = {"User-Agent": __import__("app").USER_AGENT}
    try:
        if provider.get("type") == "xtream":
            if not provider.get("lines"):
                return {"ok": False, "message": "add a line with a username and password"}
            line = provider["lines"][0]
            url = "%s/player_api.php?%s" % (provider["server"].rstrip("/"), urllib.parse.urlencode(
                {"username": line["username"], "password": line["password"]}))
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as response:
                data = json.loads(response.read(2 * 1024 * 1024).decode("utf-8", "replace") or "{}")
            info = data.get("user_info") if isinstance(data, dict) else None
            if not isinstance(info, dict) or str(info.get("auth", 1)) == "0":
                return {"ok": False, "message": "the provider rejected the login"}
            return {"ok": True, "message": "connected (%s)" % info.get("status", "ok"),
                    "info": {k: info.get(k) for k in ("status", "exp_date", "max_connections", "active_cons",
                                                      "is_trial")}}
        with urllib.request.urlopen(urllib.request.Request(provider["m3u_url"], headers=headers),
                                    timeout=timeout) as response:
            head = response.read(65536).decode("utf-8", "replace")
        if "#EXTM3U" in head or "#EXTINF" in head:
            return {"ok": True, "message": "playlist found"}
        return {"ok": False, "message": "the URL did not return an M3U playlist"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "message": redact(str(exc), provider)}


def redact(text, provider):
    """Hide the provider's logins in text shown on the page: passwords always, usernames too (long enough not to
    mangle ordinary words)."""
    for line in provider.get("lines") or []:
        if line.get("password"):
            text = text.replace(line["password"], configmod.MASK)
        if len(line.get("username") or "") >= 4:
            text = text.replace(line["username"], configmod.MASK)
    return text


# ---------------------------------------------------------------- server

class TLSConnection(ssl.SSLSocket):
    """A TLS connection that says a peer has gone in the way a plain one does, for all that writes to it."""

    def __new__(cls, *args, **kwargs):   # ssl makes these without calling __init__
        self = super().__new__(cls, *args, **kwargs)
        self._sending = threading.RLock()
        return self

    def settimeout(self, value):   # never while closed_by_peer has its own set in another thread: it puts back the one before
        with self._sending:
            super().settimeout(value)

    def send(self, data, flags=0):   # sendall comes through here too
        try:
            with self._sending:
                return super().send(data, flags)
        except (ssl.SSLEOFError, ssl.SSLZeroReturnError) as exc:
            raise BrokenPipeError(str(exc)) from None

    def closed_by_peer(self):
        """Without waiting. What is readable can also be TLS's own, so this reads, where a plain connection peeks: after a
        request that is answered with a stream nothing more is expected. Other threads ask this too (app/share.py): while one
        is writing the peer counts as there, and a write that goes nowhere ends by its own timeout."""
        if not self._sending.acquire(blocking=False):
            return False
        try:
            before = self.gettimeout()
            self.settimeout(0)
            try:
                return self.recv(1) == b""
            except (ssl.SSLWantReadError, ssl.SSLWantWriteError):
                return False
            finally:
                self.settimeout(before)
        finally:
            self._sending.release()


class CoaxHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, address, app, tunnel=False, tls=None):
        self.app = app
        self.tls = None        # the SSL context of the secure port at home. Who asks there is judged as on the plain one
        if tls is not None:
            self.use_tls(tls)
        self.tunnel = tunnel   # the cloudflared port: every request is remote
        super().__init__(address, Handler)

    def server_bind(self):
        # HTTPServer.server_bind calls socket.getfqdn(), a reverse DNS lookup that can stall for many seconds
        # on a LAN without reverse DNS. The name is unused, so skip it.
        import socketserver
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = port

    def use_tls(self, context):
        """Also with a new certificate, for the connections that come after. A context of its own each time: changing the
        one in use leaves a moment with the new certificate and the old key."""
        context.sslsocket_class = TLSConnection
        self.tls = context

    def shutdown_request(self, request):
        if self.tls is not None:   # say goodbye in TLS too: without it an answer of no stated length looks cut off
            try:
                with request._sending:   # OpenSSL's memory breaks with two threads in one connection
                    request.settimeout(0)
                    request.unwrap()
            except (OSError, ValueError):   # not waiting for the other side's, or the connection is gone
                pass
        super().shutdown_request(request)

    def get_request(self):
        sock, address = super().get_request()
        if self.tls is not None:   # the handshake waits for the connection's own thread: a slow one holds up nobody
            sock = self.tls.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
        return sock, address

    def finish_request(self, request, client_address):
        if self.tls is not None:
            request.settimeout(REQUEST_TIMEOUT)
            try:
                request.do_handshake()
            except OSError as exc:   # no TLS, an old browser, or gone
                return log.debug("TLS with %s failed: %s", client_address[0], exc)
        super().finish_request(request, client_address)

    def handle_error(self, request, client_address):
        import sys
        exc = sys.exc_info()[1]
        if isinstance(exc, DISCONNECT_ERRORS + (ssl.SSLError,)):   # also a browser that does not take the certificate
            return
        log.exception("unhandled error from %s", client_address[0] if client_address else "?")


def make_server(app, host="", port=7780, tunnel=False, tls=None):
    return CoaxHTTPServer((host, port), app, tunnel, tls)
