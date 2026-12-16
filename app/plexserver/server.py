"""The Plex facade: HTTPS on plex.port (32499) in the identity sidecar's name, coax's titles in its libraries.

The sidecar advertises this port (ADVERTISE_IP), so plex.tv hands it to the Plex apps as the server's address.
coax answers the library routes itself (sections 1 and 2, metadata, hubs, search, artwork, decisions, play queues,
timelines, the media parts) and passes every other route to the sidecar unchanged, as WonkVOD does: account,
sharing and settings stay a real Plex Media Server's business.

- Every route coax answers needs a client token the sidecar accepts (auth.py); the movies control library grants
  every movie library, the TV one every TV library (the library tells each section's kind). A title outside the
  client's grant answers 404, a sidecar that cannot answer 503.
- XML or JSON by the Accept header, as the apps ask (PMS answers XML unless JSON is preferred).
- Decisions are Direct Play when the app can play the file as it is. The part's media facts are read once
  (ffprobe, playback.py) so the app knows what it is about to play. An app that cannot (directPlay=0, or a browser
  without the container or a codec) gets a conversion decision and plays through coax's own universal transcoder
  (transcode.py: start.m3u8/start.mpd, session segments, ping, stop).
- The bytes come through coax's own VOD proxy (vodproxy.Plays): one provider connection per play, the line counted
  like a tune, ranges answered from memory where it can.
- The listener starts only once the sidecar is claimed and its certificate opens; until then the status says why
  and coax looks again every 30 seconds, so claiming it needs no restart.

Tokens are never logged: request lines are logged without their query.

Two environment variables exist for testing only and are never set in a real install:
- COAX_PLEX_VOD_BASE: hand players and the prober to another coax's /vod/ (its VPN and its line count) instead of
  this one's, so the facade can be tried next to a running coax.
- COAX_PLEX_DEBUG: log every answered request (path, status, a few harmless query fields) and failed TLS handshakes.
"""

import copy
import collections
import hashlib
import shutil
import subprocess
import ipaddress
import importlib
import json
import random
import logging
import os
import posixpath
import re
import socket
import ssl
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests
import requests.adapters
import urllib3
import urllib3.connection
import urllib3.connectionpool

from app import USER_AGENT
from app.plexserver import auth as authmod
from app.plexserver import connect as connectmod
from app.plexserver import metadata as metamod
from app.plexserver import playback
from app.plexserver import tls as tlsmod
from app.plexserver import transcode as transcodemod

CONVERT_OFF = ("This app cannot play the file as it is, and converting is switched off in coax Settings, Plex.")
HEAVY_OFF = ("This title is 4K, HDR or Dolby Vision and this app cannot play it as it is. Converting such video "
             "is off in coax Settings, Plex.")
UNKNOWN_OFF = ("coax could not read this title's video format yet, so it cannot tell whether it is 4K, HDR or Dolby "
               "Vision, and converting such video is off in coax Settings, Plex. Try again in a minute.")
log = logging.getLogger("coax.plex")

DEFAULT_PORT = 32499
DEFAULT_IDENTITY_DIR = "/plex-identity"
HANDSHAKE_TIMEOUT = 10
IDLE_TIMEOUT = 120             # an app keeps its connection open between requests; a silent one is closed
DISCONNECTED = "disconnected from Plex; press Connect to serve again"
RETRY_EVERY = 30.0             # looks again for a claimed sidecar and its certificate
FALLBACK_VERSION = "1.41.0.0"  # reported only while the sidecar's own version is unknown
SIDECAR_HINT = "Start the Plex container: set PLEX=1 in .env and run docker compose up -d"
# Plex's metadata service answers pictures (posters, cast) on these hosts; the photo transcoder fetches them for apps
# that ask through it. Any other address a client names is refused.
PLEX_IMAGE_HOSTS = ("metadata-static.plex.tv", "image.tmdb.org", "assets.fanart.tv", "artworks.thetvdb.com")
MAX_BODY = 1024 * 1024
IMAGE_LIMIT = 20 * 1024 * 1024
IMAGE_FETCHES = 8                 # pictures fetched at once: a grid asks for hundreds, each holding a thread
IMAGE_WAIT = 15.0                 # seconds a picture waits for its turn, then the app is told to ask again (503)
CONVERSION_OWNERS = 1024          # conversions remembered with the token that started them
QUEUE_AHEAD = 50                  # a play queue started on an episode holds it and the next 49
POSTER_WIDTH = 600                # pictures as Plex Media Server serves them in a grid: a poster this wide...
BACKDROP_WIDTH = 1280             # ...a backdrop this wide
SMALL_ENOUGH = 300 * 1024         # a picture at most this big is passed as it is
IMAGE_CACHE_FILES = 60000         # shrunk pictures kept on disk (about 60 KB each)
PLAYABLE = ("movie", "episode")
FORWARD_HEADERS = ("Accept", "Accept-Language", "Content-Type", "Range", "User-Agent", "If-None-Match",
                   "If-Modified-Since")
RETURN_HEADERS = ("Content-Type", "Content-Range", "Accept-Ranges", "Cache-Control", "ETag", "Last-Modified",
                  "Location", "X-Plex-Protocol", "Set-Cookie", "WWW-Authenticate", "Retry-After")
COMMON_HEADERS = (("X-Plex-Protocol", "1.0"), ("Access-Control-Allow-Origin", "*"),
                  ("Access-Control-Allow-Methods", "GET, POST, PUT, DELETE, OPTIONS"),
                  ("Access-Control-Allow-Headers", "*"),
                  ("Access-Control-Allow-Private-Network", "true"))   # Chrome asks before a web page reaches a LAN address


class Refused(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# ---------------------------------------------------------------- answers

def wants_json(accept):
    """True when the Accept header prefers JSON over XML (the highest quality wins; ties go to the first)."""
    best, best_q = None, -1.0
    for item in (accept or "").split(","):
        media, _, params = item.strip().partition(";")
        media = media.strip().lower()
        quality = 1.0
        for param in params.split(";"):
            name, _, value = param.strip().partition("=")
            if name.strip() == "q":
                try:
                    quality = float(value)
                except ValueError:
                    quality = -1
        if quality <= 0:
            continue
        if media == "application/json" or media.endswith("+json"):
            kind = "json"
        elif media in ("application/xml", "text/xml") or media.endswith("+xml"):
            kind = "xml"
        else:
            continue
        if quality > best_q:
            best, best_q = kind, quality
    return best == "json"


_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff\ud800-\udfff]")


def _xml_value(value):
    if value is True:
        return "1"
    if value is False:
        return "0"
    # XML 1.0-forbidden characters (incl. lone surrogates from provider JSON) removed:
    # one bad title must not make the whole response unparsable.
    return _XML_BAD.sub("", str(value))


def _item_tag(item):
    return "Video" if item.get("type") in ("movie", "episode", "clip", "trailer") else "Directory"


def _xml_element(tag, obj):
    element = ET.Element(tag)
    for key, value in obj.items():
        if value is None:
            continue
        if isinstance(value, dict):
            element.append(_xml_element(key, value))
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict):
                    element.append(_xml_element(_item_tag(item) if key == "Metadata" else key, item))
        else:
            element.set(key, _xml_value(value))
    return element


def to_xml(doc):
    """A PMS JSON document ({"MediaContainer": {...}}) as PMS XML: scalars are attributes, lists are child
    elements named by their key (Metadata items become Video or Directory, as PMS writes them)."""
    container = doc.get("MediaContainer", doc) if isinstance(doc, dict) else {}
    body = ET.tostring(_xml_element("MediaContainer", container), encoding="utf-8")
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + body


class DetailGate:
    """How many detail reads (/library/metadata/<key>) run at once: some apps fan out hundreds when a big library
    opens. One title at a time: 16 overall and 4 per app, so one app cannot take every turn; lists of titles (1,2,3):
    4 at once. A read waits at most WAIT seconds for its turn, then gets 429 instead of piling up. A turn covers making
    the answer, not sending it: a slow reader never holds one."""

    WAIT = 10.0
    SINGLE, PER_APP, LISTS = 16, 4, 4

    def __init__(self):
        self._cond = threading.Condition()
        self._single = 0
        self._lists = 0
        self._apps = {}

    def enter(self, app, many=False):
        deadline = time.monotonic() + self.WAIT
        with self._cond:
            while True:
                if many and self._lists < self.LISTS:
                    self._lists += 1
                    return ("lists", None)
                if not many and self._single < self.SINGLE and self._apps.get(app, 0) < self.PER_APP:
                    self._single += 1
                    self._apps[app] = self._apps.get(app, 0) + 1
                    return ("single", app)
                left = deadline - time.monotonic()
                if left <= 0:
                    return None
                self._cond.wait(left)

    def leave(self, ticket):
        with self._cond:
            kind, app = ticket
            if kind == "lists":
                self._lists -= 1
            else:
                self._single -= 1
                self._apps[app] -= 1
                if not self._apps[app]:
                    del self._apps[app]
            self._cond.notify_all()


def _blank_png():
    """A 1x1 transparent PNG: the answer for a title's missing picture."""
    import struct
    import zlib

    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00\x00")) + chunk(b"IEND", b""))


BLANK_PNG = _blank_png()


def container(**fields):
    fields.setdefault("size", 0)
    return {"MediaContainer": fields}


def _plain_url(url):
    """True when urllib and urllib3 (what requests connects with) read the same host from an address: no user part,
    no backslash, nothing else they read differently."""
    if not isinstance(url, str) or "\\" in url or any(ord(c) < 33 for c in url):
        return False
    try:
        mine = urllib.parse.urlsplit(url)
        theirs = urllib3.util.parse_url(url)
    except (ValueError, urllib3.exceptions.LocationParseError):
        return False
    if "@" in (mine.netloc or "") or theirs.auth:
        return False
    return (mine.hostname or "").lower() == (theirs.host or "").lower().strip("[]") and \
        (mine.port or None) == (theirs.port or None)


def _public_ip(text):
    """True for an address on the public internet. is_global alone lets multicast through, and 6to4 and Teredo
    addresses carry another address inside."""
    address = ipaddress.ip_address(text.split("%")[0])
    return address.is_global and not (address.is_multicast or address.is_reserved or
                                      getattr(address, "sixtofour", None) or getattr(address, "teredo", None))


def _public_addresses(host):
    """The addresses a name resolves to, or [] when it does not resolve or any of them is not public."""
    try:
        found = list(dict.fromkeys(info[4][0] for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)))
    except (OSError, UnicodeError):
        return []
    return found if all(_public_ip(address) for address in found) else []


def _local_host(url):
    """True when an artwork address does not point at the public internet (never fetched for an app), or cannot be
    read the same way by every parser (then it is treated as local: never fetched)."""
    if not _plain_url(url):
        return True
    host = urllib.parse.urlsplit(url).hostname or ""
    if host.lower() in ("localhost", "") or host.lower().endswith(".local"):
        return True
    return not _public_addresses(host)


class _PublicOnly:
    """A connection that resolves its host once, checks the answer and connects to exactly the address it checked: a
    name that answers differently the second time (DNS rebinding) cannot lead it to this network. The certificate is
    still checked against the name."""

    def _new_conn(self):
        addresses = _public_addresses(self.host)
        if not addresses:
            raise urllib3.exceptions.NewConnectionError(self, "not a public address")
        error = None
        for address in addresses:
            try:
                return urllib3.util.connection.create_connection(
                    (address, self.port), self.timeout, source_address=self.source_address,
                    socket_options=self.socket_options)
            except OSError as exc:
                error = exc
        raise urllib3.exceptions.NewConnectionError(self, "no public address answered (%s)" % error.__class__.__name__)


class _PublicHTTPConnection(_PublicOnly, urllib3.connection.HTTPConnection):
    pass


class _PublicHTTPSConnection(_PublicOnly, urllib3.connection.HTTPSConnection):
    pass


class _PublicHTTPPool(urllib3.connectionpool.HTTPConnectionPool):
    ConnectionCls = _PublicHTTPConnection


class _PublicHTTPSPool(urllib3.connectionpool.HTTPSConnectionPool):
    ConnectionCls = _PublicHTTPSConnection


class _PublicAdapter(requests.adapters.HTTPAdapter):
    """Sends a requests session through the connections above: what artwork is fetched with."""

    def init_poolmanager(self, *args, **kwargs):
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {"http": _PublicHTTPPool, "https": _PublicHTTPSPool}


def _artwork_session():
    session = requests.Session()
    session.trust_env = False
    session.mount("http://", _PublicAdapter())
    session.mount("https://", _PublicAdapter())
    return session


def _key_of(value):
    """The ratingKey in a /library/metadata/<key>[/...] address (or a library:// URI holding one), else ""."""
    text = urllib.parse.unquote(value or "")
    marker = "/library/metadata/"
    at = text.rfind(marker)
    if at < 0:
        return ""
    return text[at + len(marker):].strip("/").split("/")[0].split("?")[0]


LIVETV_REF_MARKERS = ("/livetv/", "device://", "tv.plex.providers.epg.", "tv.plex.grabbers.hdhomerun")
LIVETV_TRANSCODE_TTL = 7200.0   # a passed-through sidecar transcode session is live this long past its last request


def _is_livetv_ref(value):
    """True when an unquoted uri/key/path names a livetv (Live TV & DVR) item rather than a library title:
    the sidecar owns those, so the owned queue/decision/transcode routes must not try to resolve them."""
    if not value:
        return False
    text = urllib.parse.unquote(str(value)).lower()
    # Path-segment match, not a bare substring: a VOD address whose hostname merely
    # contains "livetv" (livetv.example.com) is a library title, not a Live TV ref.
    return text.startswith("livetv://") or any(marker in text for marker in LIVETV_REF_MARKERS)


def _xml_dict(element):
    """An XML element as a dict of its attributes and, per child tag, the list of the children's dicts: the
    shape to_xml and the JSON answer are built from, so a sidecar provider survives either rendering."""
    children = {}
    for child in element:
        children.setdefault(child.tag, []).append(_xml_dict(child))
    if not element.attrib and not children:
        return (element.text or "").strip()
    out = dict(element.attrib)
    out.update(children)
    return out


def _provider_list(body):
    """The MediaProvider dicts of a /media/providers answer, JSON or XML as the sidecar sends it."""
    if not body:
        return []
    if body.lstrip()[:1] == b"{":
        doc = json.loads(body)
        box = doc.get("MediaContainer") if isinstance(doc, dict) else None
        return [p for p in (box or {}).get("MediaProvider") or [] if isinstance(p, dict)]
    root = ET.fromstring(body)
    # An empty <MediaProvider/> element parses to a str (its text): skip non-dicts like
    # the JSON branch — one malformed entry must not drop every sidecar provider.
    return [p for p in (_xml_dict(el) for el in root.findall("MediaProvider")) if isinstance(p, dict)]


def _rewritten_location(value, base, host, scheme):
    """A passthrough Location naming the sidecar itself, rewritten onto the address the client used (the
    request Host, in the transport scheme it arrived with): the client stays on the facade instead of being
    dispatched to the sidecar's own origin. Relative locations and foreign hosts pass through untouched."""
    if not value or not base or not host:
        return value
    # The client's Host is unvalidated input: rebuild the authority from hostname[:port]
    # only (a Host carrying @, path or whitespace tricks must never aim the redirect).
    host = host.strip()
    if not host or any(c in host for c in "@/\\") or any(ord(c) <= 32 or ord(c) == 127 for c in host):
        return value
    try:
        host_parts = urllib.parse.urlsplit("//" + host)
        hostname, port = host_parts.hostname, host_parts.port
        if not hostname:
            return value
        authority_out = ("[%s]" % hostname if ":" in hostname else hostname) + (":%d" % port if port else "")
    except ValueError:
        return value
    got, want = urllib.parse.urlsplit(value), urllib.parse.urlsplit(base)
    if value.startswith("//") and not got.scheme:
        got = urllib.parse.urlsplit(value, scheme=want.scheme)   # protocol-relative: same authority test
    try:
        def authority(parts):
            return (parts.scheme.lower(), parts.hostname.lower(),
                    parts.port or (443 if parts.scheme.lower() == "https" else 80))
        if not got.scheme or not got.hostname or not want.hostname or authority(got) != authority(want):
            return value
    except ValueError:
        return value
    return urllib.parse.urlunsplit((scheme, authority_out, got.path, got.query, got.fragment))


def _sidecar_queue_id(body):
    """The sidecar's queue id in a playQueue create answer, structurally where the body is
    JSON (the PlayQueue object's playQueueID/id, else the container's playQueueID), by the
    XML attribute forms otherwise. None when no id can be found — callers must not guess."""
    try:
        doc = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        doc = None
    if isinstance(doc, dict):
        # Exactly the owners _queue_id_rewrite translates — extracting any other id
        # (container id, top-level id) would register a mapping the body never carries.
        container = doc.get("MediaContainer") if isinstance(doc.get("MediaContainer"), dict) else {}
        for owner, keys in ((container.get("PlayQueue"), ("playQueueID", "id")), (container, ("playQueueID",))):
            if isinstance(owner, dict):
                for key in keys:
                    value = owner.get(key)
                    if value is not None and str(value).isascii() and str(value).isdecimal() \
                            and len(str(value)) <= 18:
                        return int(str(value))
    match = re.search(rb"(playQueueID[\"'=:\s>]*\"?)(\d{1,18})", body) or \
        re.search(rb"<PlayQueue[^>]*\bid=\"(\d{1,18})\"", body) or \
        re.search(rb"<PlayQueue[^>]*\bid='(\d{1,18})'", body)
    return int(match.group(match.lastindex)) if match and match.lastindex else None


def _queue_id_rewrite(body, old_id, new_id):
    """A sidecar playQueue body with its queue id translated to the facade-visible id:
    the PlayQueue's id and playQueueID (JSON or XML attribute), and any /playQueues/<id>
    path the body carries. Only occurrences of the sidecar's own id change — a Metadata
    item's id that happens to equal it is never touched."""
    if not body or old_id == new_id:
        return body
    try:
        doc = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        doc = None
    if isinstance(doc, dict):
        changed = False
        container = doc.get("MediaContainer") if isinstance(doc.get("MediaContainer"), dict) else {}
        # The PlayQueue object carries id + playQueueID; the container itself can carry
        # playQueueID too (its own "id" is not the queue's and is never touched).
        for owner, keys in ((container.get("PlayQueue"), ("id", "playQueueID")), (container, ("playQueueID",))):
            if isinstance(owner, dict):
                for key in keys:
                    value = owner.get(key)
                    if value is not None and str(value) == str(old_id):
                        owner[key] = str(new_id) if isinstance(value, str) else new_id
                        changed = True

        def walk(node):
            nonlocal changed
            if isinstance(node, str):
                swapped = re.sub(r"(/playQueues/)(\d+)", lambda m: m.group(1) + (str(new_id) if int(m.group(2)) == old_id else m.group(2)), node)
                changed = changed or swapped != node
                return swapped
            if isinstance(node, list):
                return [walk(item) for item in node]
            if isinstance(node, dict):
                return {key: walk(value) for key, value in node.items()}
            return node

        doc = walk(doc)
        if changed:
            return json.dumps(doc, ensure_ascii=True).encode()
        return body
    def sub(pattern, src):
        def repl(match):
            if int(match.group(2)) != old_id:
                return match.group(0)
            tail = match.group(3) if len(match.groups()) > 2 else b""
            return match.group(1) + str(new_id).encode() + tail
        return re.sub(pattern, repl, src)
    body = sub(rb"(playQueueID[\"'=:\s>]*\"?)(\d+)", body)
    body = sub(rb'(<PlayQueue[^>]*\bid=")(\d+)(")', body)
    body = sub(rb"(<PlayQueue[^>]*\bid=')(\d+)(')", body)
    body = sub(rb'(/playQueues/)(\d+)', body)
    return body


def _queue_location_rewrite(value, old_id, new_id):
    """A Location header with its /playQueues/<id> translated to the facade-visible id."""
    return re.sub(r"(/playQueues/)(\d+)",
                  lambda m: m.group(1) + (str(new_id) if int(m.group(2)) == old_id else m.group(2)), value)


def _token_hash(token):
    """A registry binding's fingerprint of a client token (never the token itself)."""
    return hashlib.sha256(token.encode()).hexdigest() if token else ""


def _metadata(doc):
    if not isinstance(doc, dict):
        return []
    return (doc.get("MediaContainer") or {}).get("Metadata") or []


def _first_part(item):
    for media in item.get("Media") or []:
        for part in media.get("Part") or []:
            if part.get("id") is not None:
                return part
    return None


def _int(value, default=None):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _num(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _read_text(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return ""


# ---------------------------------------------------------------- request handler

class PlexHandler(BaseHTTPRequestHandler):
    server_version = "coax"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = IDLE_TIMEOUT

    # (methods, regex, handler, needs a token). The first match wins; anything else goes to the sidecar.
    ROUTES = [
        (("GET",), r"/identity", "h_identity", False),
        (("GET",), r"/", "h_root", True),
        (("GET",), r"/media/providers", "h_providers", True),
        (("GET",), r"/library/sections", "h_sections", True),
        (("GET",), r"/library/sections/all", "h_sections", True),   # Infuse lists the libraries here
        (("GET",), r"/library/sections/(\d+)", "h_section", True),
        (("GET",), r"/library/sections/(\d+)/all", "h_section_all", True),
        (("GET",), r"/library/sections/(\d+)/prefs", "h_section_prefs", True),
        (("GET",), r"/library/sections/(\d+)/search", "h_section_search", True),
        (("GET",), r"/library/sections/(\d+)/(unwatched|recentlyAdded|newest|onDeck)", "h_section_view", True),
        (("GET",), r"/library/sections/(\d+)/(genre|year|firstCharacter)", "h_section_index", True),
        (("GET",), r"/library/sections/(\d+)/(genre|year|firstCharacter)/([^/]+)", "h_section_index_items", True),
        (("GET",), r"/library/sections/(\d+)/(decade|contentRating|collection|location|sorts|filters)",
         "h_section_directories", True),
        (("GET",), r"/library/sections/(\d+)/categories", "h_section_categories", True),
        (("GET",), r"/library/sections/(\d+)/collections", "h_section_collections", True),
        (("GET",), r"/hubs/sections/(\d+)/(released|top|unwatched)", "h_ranked_hub", True),
        (("GET",), r"/library/sections/(\d+)/allLeaves", "h_section_leaves", True),
        (("GET",), r"/library/sections/(\d+)/.*", "h_section_other", True),
        (("GET",), r"/library/collections/(\d+)", "h_metadata", True),
        (("GET",), r"/library/collections/(\d+)/children", "h_children", True),
        (("GET",), r"/library/metadata/([0-9,]+)", "h_metadata", True),
        (("GET",), r"/library/metadata/(\d+)/children", "h_children", True),
        (("GET",), r"/library/metadata/(\d+)/(?:allLeaves|grandchildren)", "h_leaves", True),
        (("GET",), r"/library/metadata/(\d+)/related", "h_empty_hubs", True),
        (("GET",), r"/library/metadata/(\d+)/(thumb|art|banner|poster|clearLogo|theme)(?:/\d+)?", "h_item_image", True),
        (("GET",), r"/library/metadata/(\d+)/.*", "h_empty", True),
        (("GET",), r"/library/parts/(\d+)/indexes/.*", "h_not_found", True),   # scrub thumbnails: coax has none
        (("GET",), r"/library/parts/(\d+)(?:/.*)?", "h_part", True),
        (("PUT",), r"/library/parts/(\d+)(?:/.*)?", "h_ack", True),
        (("GET",), r"/library/search", "h_universal_search", True),
        (("GET",), r"/library/sections/search", "h_search", True),
        (("GET",), r"/search", "h_flat_search", True),
        (("GET",), r"/library/onDeck", "h_continue", True),
        (("GET",), r"/library/recentlyAdded", "h_library_recent", True),
        (("GET",), r"/library/all", "h_library_all", True),
        (("GET",), r"/library/.*", "h_empty", True),
        (("GET",), r"/hubs", "h_hubs", True),
        (("GET",), r"/hubs/promoted", "h_hubs", True),
        (("GET",), r"/hubs/search", "h_search", True),
        (("GET",), r"/hubs/continueWatching", "h_continue_hub", True),   # the hub itself (Plezy reads Hub)
        (("GET",), r"/hubs/(?:home/)?continueWatching(?:/items)?", "h_continue", True),
        (("GET",), r"/hubs/sections/(\d+)/continueWatching(?:/items)?", "h_continue", True),
        (("GET",), r"/hubs/sections/(\d+)(?:/.*)?", "h_section_hubs", True),
        (("GET",), r"/hubs/home/recentlyAdded", "h_recent", True),
        (("GET",), r"/hubs/.*", "h_empty_hubs", True),
        (("GET",), r"/photo/:/transcode", "h_photo_transcode", True),
        (("GET",), r"/photo/coax/([A-Za-z]+)/([0-9A-Za-z_:-]+)", "h_photo", True),
        (("GET",), r"/video/:/transcode/universal/decision", "h_decision", True),
        (("GET",), r"/video/:/transcode/universal/start\.(m3u8|mpd)", "h_transcode_start", True),
        (("GET",), r"/video/:/transcode/universal/session/([A-Za-z0-9_-]+)/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.$-]+)",
         "h_transcode_file", False),   # checked in the handler: the token, or the address that started it
        (("GET",), r"/video/:/transcode/universal/ping", "h_transcode_ping", True),
        (("GET",), r"/video/:/transcode/universal/stop", "h_transcode_stop", True),
        (("POST",), r"/playQueues", "h_queue_create", True),
        (("GET", "PUT"), r"/playQueues/(\d+)(?:/.*)?", "h_queue", True),
        (("DELETE",), r"/playQueues/(\d+)(?:/.*)?", "h_ack", True),
        (("GET", "POST", "PUT"), r"/:/timeline", "h_timeline", True),
        (("GET", "POST", "PUT"), r"/:/progress", "h_progress", True),
        (("PUT", "POST"), r"/actions/removeFromContinueWatching", "h_remove_continue", True),
        (("GET", "POST", "PUT"), r"/:/scrobble", "h_scrobble", True),
        (("GET", "POST", "PUT"), r"/:/unscrobble", "h_unscrobble", True),
        (("GET",), r"/:/prefs", "h_prefs", True),
        (("GET",), r"/clients", "h_clients", True),
        (("GET",), r"/status/sessions", "h_sessions", True),
        # Live notifications (websocket or event stream): coax has none to send, and the apps refresh without them.
        (("GET",), r"/:/(?:websockets|eventsource)/notifications", "h_no_notifications", True),
    ]
    COMPILED = [(methods, re.compile("^" + pattern + "$"), name, needs)
                for methods, pattern, name, needs in ROUTES]

    @property
    def service(self):
        return self.server.service

    @property
    def library(self):
        library = self.service.library
        if library is None:
            raise Refused(503, "the Plex library is not available")
        return library

    def log_message(self, fmt, *args):
        pass   # request lines carry tokens in their query; _dispatch logs the path alone

    def log_error(self, fmt, *args):
        pass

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

    def do_OPTIONS(self):
        self._send(204, b"", None)

    def _dispatch(self, method):
        if not self.path.startswith("/") or self.path.startswith("//"):
            # Only an origin-form path: anything else ("@host/...", "//host/...", a full URL) could steer the
            # sidecar passthrough to another host.
            self.close_connection = True   # any declared body stays unread
            return self._send(400, b"", None)
        parsed = urllib.parse.urlsplit(self.path)
        self.route_path = parsed.path or "/"
        self.raw_query = parsed.query
        self.query = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query, keep_blank_values=True).items()}
        self.grant = None
        self._items = {}
        self._kinds = None
        self.body = b""
        # Captured once per request: registry checks, bindings and the passthrough base
        # all use this one sidecar identity, so a mid-request destination change cannot
        # split a check-then-use across two sidecars.
        self._identity = self.service.identity_url()
        self._queue_translation = None
        try:
            length = _int(self.headers.get("Content-Length"), 0)
            if length > MAX_BODY:
                self.close_connection = True   # body unread: it must not be reparsed as the next request
                raise Refused(413, "request body is too large")
            if length > 0:
                self.body = self.rfile.read(length)   # read even when unused: the connection is kept alive
            if getattr(self.service, "_httpd", self.server) is not self.server:
                # Plex switched off or disconnected since this connection opened: kept-alive app connections end
                # here instead of being served until they close.
                self.close_connection = True
                raise Refused(503, "Coax is switched off")
            lookup = "GET" if method == "HEAD" else method
            # Canonical path (decoded + dot-resolved), as the sidecar's own routing sees
            # it: routes are matched on the raw spelling first, then on this form, so a
            # non-canonical spelling (/playQueues/, /video/%3A/transcode/...) still lands
            # on its owned handler (and its livetv registration/translation) instead of
            # falling through to a raw passthrough the registries never see.
            gate_path = posixpath.normpath(urllib.parse.unquote(self.route_path))
            gate_path = "/" + gate_path.lstrip("/")   # normpath preserves exactly-two leading slashes: collapse for prefix checks
            # Raw non-catch-all first, then the canonical spelling, then raw catch-alls:
            # a catch-all (/library/.*) must not pre-empt the canonical match — an
            # encoded %2F in a real path would otherwise land on the empty handler.
            for candidate, catchall in ((self.route_path, False), (gate_path, None), (self.route_path, True)):
                matched = None
                for methods, pattern, name, needs in self.COMPILED:
                    if catchall is not None and (".*" in pattern.pattern) != catchall:
                        continue
                    match = pattern.match(candidate)
                    if match and lookup in methods:
                        matched = (name, needs, match)
                        break
                if matched:
                    self.route_path = candidate
                    name, needs, match = matched
                    if needs:
                        self._authorize()
                    log.debug("Plex: %s %s", method, self.route_path)
                    return getattr(self, name)(*match.groups())
            # An owned route spelled with escapes (/video/%3A/transcode/...) matches no
            # pattern above and would fall through to the sidecar passthrough: with live
            # off, a livetv-referencing transcode/queue request is gated here too.
            livetv_ref = any(_is_livetv_ref(self.query.get(name)) for name in ("uri", "key", "path"))
            if not self._live_on() and (gate_path.startswith(
                    ("/livetv", "/tv.plex.providers.", "/media/grabbers", "/media/subscriptions")) or
                    (livetv_ref and gate_path.startswith(("/video/:/transcode", "/playQueues")))):
                raise Refused(404, "Not Found")   # live off: the switch stops livetv serving here too
            return self._passthrough(method)
        except Refused as exc:
            self._send(exc.status, (exc.message + "\n").encode("utf-8"), "text/plain; charset=utf-8")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError, ssl.SSLError):
            self.close_connection = True
        except Exception:  # noqa: BLE001 - one bad request never takes the listener down
            log.exception("Plex: error answering %s %s", method, self.route_path)
            try:
                self._send(500, b"internal error\n", "text/plain; charset=utf-8")
            except OSError:
                self.close_connection = True

    def _authorize(self):
        token = authmod.token_of(self.headers, self.query)
        if not token:
            raise Refused(401, "Unauthorized")
        try:
            grant = self.service.auth.authorize(token)
        except authmod.Unavailable as exc:
            if time.monotonic() - self.service.auth_warned > 60:   # an app retries many routes at once: once a minute
                self.service.auth_warned = time.monotonic()
                log.warning("Plex: cannot check a client: %s", exc)
            raise Refused(503, "Authorization service unavailable")
        if not grant.valid:
            raise Refused(401, "Unauthorized")
        self.grant = grant

    def _sections(self):
        """{section id: Directory} of the library, read once per request."""
        if self._kinds is None:
            doc = self.library.sections()
            self._kinds = {str(d.get("key")): d for d in (doc.get("MediaContainer") or {}).get("Directory") or []}
        return self._kinds

    def _allowed(self, section_id):
        directory = self._sections().get(str(section_id))
        if not self.grant or directory is None:
            return False
        return self.grant.movies if directory.get("type") == "movie" else self.grant.tv

    def _need_section(self, section_id):
        if not self._allowed(section_id):
            raise Refused(404, "Not Found")
        return int(section_id)

    def _section_title(self, section_id):
        return (self._sections().get(str(section_id)) or {}).get("title") or ""

    def _kind_allowed(self, item):
        kind = item.get("type")
        if kind == "movie":
            return bool(self.grant and self.grant.movies)
        if kind in ("show", "season", "episode"):
            return bool(self.grant and self.grant.tv)
        if kind == "collection":
            return self._kind_allowed({"type": item.get("subtype")})
        return False

    def _item(self, rating_key, children=False):
        """The Metadata entry for a ratingKey, if the client may see it; else 404."""
        key = (str(rating_key), children)
        if key not in self._items:
            self._items[key] = self.library.metadata(str(rating_key), children=children)
        doc = self._items[key]
        items = _metadata(doc)
        head = items[0] if items and not children else ((doc or {}).get("MediaContainer") if doc else None)
        if not head:
            raise Refused(404, "Not Found")
        if not children and not self._kind_allowed(head):
            raise Refused(404, "Not Found")
        return doc

    def send_response(self, code, message=None):
        if os.environ.get("COAX_PLEX_DEBUG"):
            keys = sorted(k for k in getattr(self, "query", {}) if "token" not in k.lower())
            q = {k: self.query[k][:120] for k in keys if k in ("path", "directPlay", "directStream", "protocol",
                                                                "mediaIndex", "partIndex", "type", "uri", "key")}
            log.info("Plex debug: %s %s %s -> %s %s", self.client_address[0], self.command,
                     getattr(self, "route_path", self.path.split("?")[0]), code, q)
        super().send_response(code, message)

    # -- answers
    def _send(self, status, body, content_type, headers=()):
        self.send_response(status)
        for key, value in COMMON_HEADERS:
            self.send_header(key, value)
        if content_type:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD" and body:
            self.wfile.write(body)

    def _answer(self, doc, status=200):
        if wants_json(self.headers.get("Accept")):
            # ensure_ascii: a lone surrogate in a provider title would crash a raw
            # UTF-8 encode; escaped, the JSON stays valid and round-trips.
            body = json.dumps(doc, ensure_ascii=True, separators=(",", ":")).encode("utf-8")
            return self._send(status, body, "application/json", (("Cache-Control", "no-cache"),))
        self._send(status, self.service.render_xml(doc), "text/xml;charset=utf-8", (("Cache-Control", "no-cache"),))

    def _paging(self):
        def value(name):
            if name in self.query:
                return self.query[name]
            return self.headers.get(name)
        start, size = _int(value("X-Plex-Container-Start")), _int(value("X-Plex-Container-Size"))
        return max(start or 0, 0), (max(size, 0) if size is not None else None)

    def _filter(self, doc):
        """Drop what the client's grant does not cover from a hub or search answer."""
        def visible(item):
            kind = item.get("type")
            if kind == "movie":
                return self.grant.movies
            if kind in ("show", "season", "episode"):
                return self.grant.tv
            return True
        if not isinstance(doc, dict) or self.grant is None or (self.grant.movies and self.grant.tv):
            return doc
        doc = copy.deepcopy(doc)
        box = doc.get("MediaContainer") or {}
        for name in ("Metadata", "Directory"):
            if isinstance(box.get(name), list):
                box[name] = [i for i in box[name] if visible(i)]
        if isinstance(box.get("Hub"), list):
            hubs = []
            for hub in box["Hub"]:
                if not visible(hub):
                    continue
                for name in ("Metadata", "Directory"):
                    if isinstance(hub.get(name), list):
                        hub[name] = [i for i in hub[name] if visible(i)]
                        hub["size"] = len(hub[name])
                hubs.append(hub)
            box["Hub"] = hubs
        if isinstance(box.get("SearchResult"), list):
            box["SearchResult"] = [r for r in box["SearchResult"] if visible(r.get("Metadata") or {})]
        for name in ("Hub", "Metadata", "SearchResult"):
            if isinstance(box.get(name), list):
                box["size"] = len(box[name])
        return doc

    # -- server
    def h_identity(self):
        identity = self.service.identity()
        self._answer(container(claimed=identity.claimed, machineIdentifier=identity.machine_id,
                               version=self.service.version()))

    def _transcoder_attrs(self):
        """What a server says about its converter. Plex Web reads these from / and from /media/providers (its
        connection test) before it plays anything: without them it decides on its own that the server cannot
        convert and says "not powerful enough" without ever asking."""
        on = self._converting()
        return dict(transcoderActiveVideoSessions=self.service.transcoder.count(), transcoderAudio=on,
                    transcoderVideo=on, transcoderSubtitles=on, transcoderLyrics=False,
                    transcoderVideoBitrates=",".join(str(b) for b in transcodemod.QUALITY_BITRATES),
                    transcoderVideoQualities=",".join(str(i) for i in range(len(transcodemod.QUALITY_BITRATES))),
                    transcoderVideoResolutions="128,128,160,240,320,480,768,720,720,1080,1080,1080,1080",
                    streamingBrainVersion=2, streamingBrainABRVersion=3)

    def h_root(self):
        identity = self.service.identity()
        self._answer(container(
            size=2, allowCameraUpload=False, allowChannelAccess=False, allowSharing=True, allowSync=False,
            claimed=identity.claimed, friendlyName=identity.friendly_name, machineIdentifier=identity.machine_id,
            myPlex=True, myPlexSigninState="ok", platform="Linux", platformVersion="", updatedAt=int(time.time()),
            version=self.service.version(), **self._transcoder_attrs(),
            Directory=[{"count": 1, "key": "hubs", "title": "hubs"}, {"count": 1, "key": "library", "title": "library"}]))

    def h_prefs(self):
        name = self.service.identity().friendly_name
        self._answer(container(size=1, Setting=[{"id": "FriendlyName", "label": "Friendly name", "type": "text",
                                                 "default": "", "value": name, "hidden": False, "advanced": False,
                                                 "group": "general"}]))

    def h_clients(self):
        self._answer(container(size=0, Server=[]))

    def h_no_notifications(self):
        self.close_connection = True
        raise Refused(404, "no live notifications")

    def h_sessions(self):
        self._answer(container(size=0, Metadata=[]))

    def h_ack(self, *_args):
        sidecar_id = None
        if _args and self.route_path.startswith("/playQueues/"):
            sidecar_id = self._livetv_queue(_args[0], _token_hash(authmod.token_of(self.headers, self.query)))
        if sidecar_id is not None:
            status = self._queue_passthrough(int(_args[0]), sidecar_id)
            if isinstance(status, tuple):
                status = status[0]
            # Only a whole-queue DELETE forgets the routing; deleting one item of the
            # queue (/playQueues/<id>/items/...) leaves the queue itself live.
            if re.fullmatch(r"/playQueues/\d+/?", self.route_path or "") and \
                    (status is None or status < 400 or status == 404):
                with self.service._livetv_lock:
                    self.service._livetv_queues.pop(int(_args[0]), None)
            return status
        if _args and re.fullmatch(r"/playQueues/\d+(?:/.*)?", self.route_path or ""):
            # A known livetv queue (whole queue or any item sub-path) addressed with
            # another client's token (or none): the generic parts-ack would fake a
            # change that never reached the sidecar — 404 instead.
            with self.service._livetv_lock:
                entry = self.service._livetv_queues.get(int(_args[0]))
            if entry is not None and entry[0] > time.monotonic():
                raise Refused(404, "Not Found")
        if _args and re.fullmatch(r"/playQueues/\d+/?", self.route_path or ""):
            # A whole-queue DELETE of a local VOD queue forgets it (item deletes above
            # leave the queue live, as with livetv queues) — but only for a title this
            # client's grant may play: queues carry no owner, so the kind check h_queue
            # applies is what stops one client's token deleting another's TV queue.
            queue = self.service.queues.get(int(_args[0]))
            if queue is not None:
                try:
                    item = _metadata(self._item(queue[0]))[0]
                except Exception:  # noqa: BLE001 - unresolvable queue: forget nothing
                    item = None
                if item is None or not self._kind_allowed({"type": item.get("type")}):
                    raise Refused(404, "Not Found")
                self.service.queues.forget(int(_args[0]))
        self._answer(container())

    def h_empty(self, *_args):
        self._answer(container(size=0, Metadata=[]))

    def h_empty_hubs(self, *_args):
        self._answer(container(size=0, Hub=[]))

    def _directories(self):
        if getattr(self.service, "library", None) is None:
            # The library failed to load at startup (main logs it and keeps the listener;
            # the self.library property would 503): providers/discovery must still answer
            # — Live TV rides the sidecar merge below.
            return [], {"MediaContainer": {"size": 0, "Directory": []}}
        doc = self.library.sections()
        return [d for d in (doc.get("MediaContainer") or {}).get("Directory") or []
                if self._allowed(d.get("key"))], doc

    def h_providers(self):
        directories = []
        for directory in self._directories()[0]:
            directory = dict(directory)
            sid = str(directory.get("key"))
            directory.setdefault("id", sid)
            directory["key"] = "/library/sections/" + sid
            directory.setdefault("hubKey", "/hubs/sections/" + sid)
            directory.setdefault("Pivot", [
                {"id": "recommended", "key": "/hubs/sections/" + sid, "type": "hub", "title": "Recommended",
                 "context": "content.discover", "symbol": "star"},
                {"id": "library", "key": "/library/sections/%s/all?type=%s" % (
                    sid, 1 if directory.get("type") == "movie" else 2),
                 "type": "list", "title": "Library", "context": "content.library", "symbol": "library"}])
            directories.append(directory)
        if directories:
            directories.insert(0, {"hubKey": "/hubs", "title": "Home"})
        identity = self.service.identity()
        providers = [{"identifier": "com.plexapp.plugins.library", "title": "Library", "types": "video",
                      "protocols": "stream", "Feature": [
                          {"key": "/library/sections", "type": "content", "Directory": directories},
                          {"key": "/hubs/search", "type": "search"},
                          {"key": "/library/metadata", "type": "metadata"},
                          {"key": "/hubs/promoted", "type": "promoted"},
                          {"key": "/hubs/continueWatching", "type": "continuewatching"},
                          {"flavor": "universal", "key": "/playQueues", "type": "playqueue"},
                          {"key": "/:/timeline", "type": "timeline", "scrobbleKey": "/:/scrobble",
                           "unscrobbleKey": "/:/unscrobble"},
                          {"key": "/library/search", "type": "universalsearch"}]}]
        providers += self._sidecar_providers()
        self._answer(container(
            size=len(providers), friendlyName=identity.friendly_name, machineIdentifier=identity.machine_id,
            version=self.service.version(), platform="Linux", myPlex=True, myPlexSigninState="ok",
            allowSync=False, **self._transcoder_attrs(), MediaProvider=providers))

    def _sidecar_providers(self):
        """The sidecar's own MediaProvider entries (its Live TV providers), asked with the client's token and
        its Accept, after coax's library provider and deduped by identifier. Any failure degrades to
        library-only with a warning: /media/providers must never 503 over the sidecar's livetv list."""
        if not self._live_on():
            return []   # live TV is switched off: the sidecar's providers stay unserved, and no
            # providers answer pays a sidecar round-trip for a list nobody may see
        base = self._sidecar_identity()
        if not base:
            log.warning("Plex: live providers unavailable (no sidecar address)")
            return []
        headers = {}
        token = authmod.token_of(self.headers, self.query)
        if token:
            headers["X-Plex-Token"] = token
        accept = self.headers.get("Accept")
        if accept:
            headers["Accept"] = accept
        try:
            resp = self.service.http.get(base + "/media/providers", headers=headers, timeout=5,
                                         allow_redirects=False, stream=True)
        except Exception as exc:  # noqa: BLE001 - degraded below, never raised into the answer
            log.warning("Plex: live providers unavailable (%s)", exc.__class__.__name__)
            return []
        try:
            if resp.status_code != 200:
                log.warning("Plex: live providers unavailable (sidecar answered %d)", resp.status_code)
                return []
            # Bounded read: a hanging/trickling sidecar must not grow this without limit
            # (the 5 s timeout is per-read, not total). Oversized degrades like any failure.
            buf = bytearray()
            for chunk in resp.iter_content(64 * 1024):
                buf += chunk
                if len(buf) > 2 * 1024 * 1024:
                    log.warning("Plex: live providers unavailable (sidecar answer too large)")
                    return []
            seen = {"com.plexapp.plugins.library"}   # coax's own entry stays first and wins
            providers = []
            for provider in _provider_list(bytes(buf)):
                identifier = provider.get("identifier")
                if identifier:
                    if identifier in seen:
                        continue
                    seen.add(identifier)
                providers.append(provider)
            return providers
        except Exception as exc:  # noqa: BLE001 - degraded below, never raised into the answer
            log.warning("Plex: live providers unavailable (%s)", exc.__class__.__name__)
            return []
        finally:
            resp.close()

    # -- library
    def h_sections(self):
        directories, doc = self._directories()
        box = dict(doc.get("MediaContainer") or {})
        box.update(Directory=directories, size=len(directories))
        self._answer({"MediaContainer": box})

    def h_section(self, sid):
        self._answer(self.library.section(self._need_section(sid)))

    def h_section_all(self, sid):
        sid = self._need_section(sid)
        start, size = self._paging()
        filters = {k: v for k, v in self.query.items()
                   if not k.startswith("X-Plex-") and k not in ("sort", "type", "includeCollections",
                                                                "includeAdvanced", "includeExternalMedia")}
        type_ = _int(self.query.get("type"))
        self._answer(self.library.section_all(sid, start, size, sort=self.query.get("sort") or None, type_=type_,
                                              filters=filters or None))

    def h_section_prefs(self, sid):
        self._need_section(sid)
        self._answer(container(size=0, Setting=[]))

    def h_section_search(self, sid):
        sid = self._need_section(sid)
        query = self.query.get("query") or self.query.get("title") or ""
        if hasattr(self.library, "section_search"):   # only that library's titles
            start, size = self._paging()
            doc = self.library.section_search(sid, query, start if size is not None else None, size)
            if doc is None:
                raise Refused(404, "Not Found")
            return self._answer(doc)
        doc = self.library.search(query, limit=_int(self.query.get("limit"), 20) or 20)
        movies = self._sections()[str(sid)].get("type") == "movie"
        wanted = ("movie",) if movies else ("show", "season", "episode")
        items = [i for i in _flatten_results(doc) if i.get("type") in wanted]
        self._answer(container(size=len(items), librarySectionID=sid, Metadata=items))

    def h_section_view(self, sid, view):
        """The section menu's lists: Unwatched, Recently Added, Newest (50 unpaged, as PMS) and Continue Watching."""
        sid = self._need_section(sid)
        start, size = self._paging()
        if view == "onDeck":
            return self._answer(self.library.continue_watching_container(
                sid, start if size is not None or start else None, size))
        if view != "unwatched" and size is None:
            start, size = 0, 50
        sort = {"recentlyAdded": "addedAt:desc", "newest": "originallyAvailableAt:desc"}.get(view)
        self._answer(self.library.section_all(sid, start, size, sort=sort or self.query.get("sort") or None,
                                              filters={"unwatched": "1"} if view == "unwatched" else None))

    def h_section_index(self, sid, index):
        """By Genre, By Year and By First Letter: one Directory per value."""
        sid = self._need_section(sid)
        lister = {"genre": self.library.genres, "year": self.library.years,
                  "firstCharacter": self.library.first_characters}[index]
        self._answer(lister(sid))

    def h_section_collections(self, sid):
        """A library's collections: one per genre."""
        start, size = self._paging()
        self._answer(self.library.collections(self._need_section(sid), start, size))

    def h_ranked_hub(self, sid, which):
        """A recommended row's own list (Recently Released, Top Rated, Top Unwatched)."""
        self._answer(self.library.ranked_hub_container(self._need_section(sid), which))

    def h_section_categories(self, sid):
        """The Categories tab of Plex's apps and Plezy: one tile per genre, its key the library's list of that genre
        (/library/sections/<id>/all?genre=<id>), as Plex Media Server answers it."""
        sid = self._need_section(sid)
        doc = self.library.genres(sid)
        box = dict(doc["MediaContainer"])
        tiles = []
        for d in box.get("Directory") or []:
            key = d.get("fastKey") or "/library/sections/%s/all?genre=%s" % (sid, d.get("key"))
            tiles.append({"key": key, "title": d.get("title"), "type": "genre", "size": d.get("size")})
        box.update(Directory=tiles, size=len(tiles), viewGroup="secondary")
        self._answer({"MediaContainer": box})

    def h_section_index_items(self, sid, index, value):
        """One genre, year or letter opened: that section's /all with the filter."""
        sid = self._need_section(sid)
        start, size = self._paging()
        self._answer(self.library.section_all(sid, start, size, sort=self.query.get("sort") or None,
                                              filters={index: urllib.parse.unquote(value)}))

    def h_section_directories(self, sid, index):
        """By Decade, By Content Rating, collections, folders and the sort and filter menus: Directory lists."""
        self._answer(self.library.directories(self._need_section(sid), index))

    def h_section_leaves(self, sid):
        """Every episode of a TV library (a sync app's episode pass), paged, with the /all filters."""
        sid = self._need_section(sid)
        start, size = self._paging()
        filters = {k: v for k, v in self.query.items()
                   if not k.startswith("X-Plex-") and k not in ("sort", "type", "excludeAllLeaves")}
        movies = self._sections()[str(sid)].get("type") == "movie"
        self._answer(self.library.section_all(sid, start, size, sort=self.query.get("sort") or None,
                                              type_=1 if movies else 4, filters=filters or None))

    def h_section_other(self, sid):
        sid = self._need_section(sid)
        kind = self._sections()[str(sid)].get("type") or "movie"
        self._answer(container(size=0, librarySectionID=sid, librarySectionTitle=self._section_title(sid),
                               viewGroup=kind, Metadata=[]))

    def _background_sync(self):
        """A library sync running in the background of an app (Infuse sends skipRefresh and a product ending in
        -Library, item after item through the whole library): it may read what is known, never start a probe."""
        product = (self.headers.get("X-Plex-Product") or self.query.get("X-Plex-Product") or "").strip().lower()
        return "skipRefresh" in self.query and product.endswith("-library")

    def h_metadata(self, keys):
        many = "," in keys
        admitted = self.service.detail_gate.enter(self._client_key() if hasattr(self, "_client_key")
                                                  else self.client_address[0], many)
        if not admitted:
            raise Refused(429, "Too Many Requests")
        try:
            doc = self._metadata(keys)
        finally:
            self.service.detail_gate.leave(admitted)
        self._answer(doc)

    def _metadata(self, keys):
        found, base = [], None
        for key in [k for k in keys.split(",") if k][:100]:
            try:
                doc = self._item(key)
            except Refused:
                if "," in keys:
                    continue   # a list asks for what it can see; a single title answers 404
                raise
            items = _metadata(doc)
            base = base or doc
            # Browsing never reads a file: an app scrolling through episodes asks for each one's details, and a
            # probe of each would open a provider connection per title looked at. The facts are read when a title
            # is played (its play queue, or the playback decision), and kept.
            found.extend(items)
        if base is None:
            raise Refused(404, "Not Found")
        box = dict(base["MediaContainer"])
        box.update(Metadata=self._steered(found), size=len(found))
        return {"MediaContainer": box}

    def h_children(self, key):
        self._item(key)
        start, size = self._paging()
        if size is None and not start:
            return self._answer(self._item(key, children=True))
        doc = self.library.metadata(str(key), children=True, start=start, size=size)
        if doc is None:
            raise Refused(404, "Not Found")
        self._answer(doc)

    def h_leaves(self, key):
        self._item(key)
        start, size = self._paging()
        doc = self.library.grandchildren(str(key), start, size)
        if doc is None:
            raise Refused(404, "Not Found")
        self._answer(doc)

    def h_hubs(self):
        """The home hubs; identifier= (comma-separated hubIdentifier values) keeps only those, count= trims each."""
        doc = self._filter(self.library.hubs(None))
        wanted = {i for i in (self.query.get("identifier") or "").split(",") if i}
        count = _int(self.query.get("count"))
        if wanted or count is not None:
            doc = copy.deepcopy(doc)
            box = doc["MediaContainer"]
            box["Hub"] = [h for h in box.get("Hub") or [] if not wanted or h.get("hubIdentifier") in wanted]
            for hub in box["Hub"]:
                if count is not None and isinstance(hub.get("Metadata"), list) and len(hub["Metadata"]) > count:
                    hub["Metadata"], hub["more"] = hub["Metadata"][:max(count, 0)], True
                    hub["size"] = len(hub["Metadata"])
            box["size"] = len(box["Hub"])
        self._answer(doc)

    def h_section_hubs(self, sid):
        self._answer(self.library.hubs(self._need_section(sid)))

    def h_recent(self):
        """The home screen's "Recently Added" hub, opened: every library's newest titles of one kind."""
        finder = getattr(self.library, "recently_added", None)
        if finder is None:
            return self.h_empty_hubs()
        type_ = _int(self.query.get("type"), 1)
        if not (self.grant.movies if type_ == 1 else self.grant.tv):
            return self._answer(container(size=0, Metadata=[]))
        start, size = self._paging()
        self._answer(finder(type_, start if size is not None else None, size))

    def h_continue(self, sid=None):
        """Continue Watching opened by its hub key, and /library/onDeck: titles with a resume point."""
        start, size = self._paging()
        start = start if size is not None or start else None
        if sid is not None:
            return self._answer(self.library.continue_watching_container(self._need_section(sid), start, size))
        self._answer(self._filter(self.library.continue_watching_container(None, start, size)))

    def h_continue_hub(self):
        """/hubs/continueWatching: the Continue Watching hub with its titles, as Plex Media Server answers it."""
        hub = self.library._continue_hub(None)
        self._answer(self._filter({"MediaContainer": {"size": 1, "allowSync": False, "Hub": [hub]}}))

    def h_not_found(self, *_args):
        raise Refused(404, "Not Found")

    def h_library_recent(self):
        """/library/recentlyAdded: every library's newest movies and shows the client may see, merged."""
        start, size = self._paging()
        self._answer(self.library.recently_added_all(self.grant.movies, self.grant.tv, start, size))

    def h_library_all(self):
        """/library/all?type=1|2: one kind across every library, with the /all filters."""
        type_ = _int(self.query.get("type"))
        if not ((type_ == 1 and self.grant.movies) or (type_ == 2 and self.grant.tv)):
            return self.h_empty()
        start, size = self._paging()
        filters = {k: v for k, v in self.query.items() if not k.startswith("X-Plex-") and k not in ("sort", "type")}
        self._answer(self.library.all_titles(type_, start, size, sort=self.query.get("sort") or None,
                                             filters=filters))

    def h_universal_search(self):
        """/library/search, the universalsearch feature: SearchResult entries, not hubs."""
        start, size = self._paging()
        if size is None:
            start, size = 0, _int(self.query.get("limit"), 20) or 20
        query = self.query.get("query") or self.query.get("title") or ""
        self._answer(self._filter(self.library.universal_search(query, start, size)))

    def h_flat_search(self):
        """/search: a flat list of matches, as Plex Media Server answers it (not hubs)."""
        start, size = self._paging()
        if size is None:
            start, size = 0, _int(self.query.get("limit"), 20) or 20
        query = self.query.get("query") or self.query.get("title") or ""
        self._answer(self._filter(self.library.flat_search(query, start or 0, min(size, 200))))

    def h_search(self):
        query = self.query.get("query") or self.query.get("title") or ""
        limit = _int(self.query.get("limit"), 20) or 20
        self._answer(self._filter(self.library.search(query, limit=limit)))

    # -- artwork
    def h_item_image(self, key, which):
        self._item(key)
        self._image(key, which)

    def h_photo(self, which, key):
        self._item(key)   # a title outside the libraries shared with this user has no artwork either
        self._image(key, which)

    def h_photo_transcode(self):
        source = urllib.parse.unquote(self.query.get("url") or "")
        path = urllib.parse.urlsplit(source).path   # apps add their own query (a token, a size) to the url
        match = re.match(r"^/photo/coax/([A-Za-z]+)/([0-9A-Za-z_:-]+)$", path)
        if match:
            self._item(match.group(2))
            return self._image(match.group(2), match.group(1))
        match = re.match(r"^/library/metadata/(\d+)/(thumb|art|banner|poster|clearLogo)(?:/\d+)?$", path)
        if match:
            self._item(match.group(1))
            return self._image(match.group(1), match.group(2))
        parsed = urllib.parse.urlsplit(source)
        if parsed.scheme == "https" and (parsed.hostname or "") in PLEX_IMAGE_HOSTS and _plain_url(source):
            # a cast photo or poster from Plex's metadata service, answered as Plex Media Server does
            body, content_type = self.service.fetch_image(source)
            return self._send(200, body, content_type, (("Cache-Control", "max-age=86400"),))
        raise Refused(404, "Not Found")   # never fetches any other address a client names

    def _image(self, key, which):
        finder = getattr(self.library, "image_url", None)
        target = finder(key, which) if callable(finder) else None
        if target and str(target).lower().startswith(("http://", "https://")):
            try:
                body, content_type = self.service.small_image(target, which in ("art", "backdrop"))
                return self._send(200, body, content_type, (("Cache-Control", "max-age=86400"),))
            except Refused as exc:
                if exc.status == 503:   # too many at once: the app asks again, a blank would stay for an hour
                    raise
        # The title is known (the caller checked) but has no picture, or its picture cannot be fetched: a blank
        # image, never a 404 (an app holding an old picture address may not cope with one). Short cache: the
        # real picture may come with Plex's details.
        self._send(200, BLANK_PNG, "image/png", (("Cache-Control", "max-age=3600"),))

    # -- playback
    def _live_on(self):
        """Plex Live TV is switched on (the one gate every livetv forwarding path shares)."""
        return self.service.settings().get("live_enabled") is True

    def _livetv_request(self):
        """The request names a livetv item (uri, key or path) while Plex Live TV is switched
        on: the sidecar's own playback, passed through with the client's token rather than
        resolved against coax's library. Live off, livetv refs fall through to the owned
        routes (which cannot resolve them) — the switch stops new livetv playback here even
        though the sidecar's own objects remain for direct clients."""
        if not self._live_on():
            return False
        return any(_is_livetv_ref(self.query.get(name)) for name in ("uri", "key", "path"))

    def _livetv_ref_on(self, value):
        return self._live_on() and _is_livetv_ref(value)

    def _sidecar_identity(self):
        """The sidecar destination captured at dispatch for this request (see _dispatch)."""
        return getattr(self, "_identity", None) or self.service.identity_url()

    def _session_lock(self, sid):
        """The lock serializing one sidecar session's start/stop passthroughs: a stop in
        flight to the sidecar must land before a replacement start for the same
        client-chosen session id is forwarded, or the delayed stop kills the new tune
        remotely while the facade routing rightly survives it. Handing out a lock pins it
        (refcount): eviction only ever drops zero-ref locks, so a lock fetched by one
        thread can never be replaced under it by another thread's spray of session ids —
        pair with _release_session_lock."""
        with self.service._livetv_lock:
            locks = self.service._livetv_session_locks
            refs = self.service._livetv_session_lock_refs
            lock = locks.get(sid)
            if lock is None:
                lock = locks[sid] = threading.Lock()
            refs[sid] = refs.get(sid, 0) + 1
            if len(locks) > 256:
                for old in [k for k in locks if k != sid and not refs.get(k)]:
                    locks.pop(old, None)
                    if len(locks) <= 128:
                        break
            return lock

    def _release_session_lock(self, sid, lock):
        lock.release()
        with self.service._livetv_lock:
            refs = self.service._livetv_session_lock_refs
            if refs.get(sid, 0) <= 1:
                refs.pop(sid, None)
            else:
                refs[sid] -= 1

    def _livetv_passthrough(self):
        sid = self._session_id()
        # Pings do not take the session lock: they create nothing, and holding the lock
        # across a slow ping would make the owner's stop wait on it (up to the read
        # timeout) before it is even forwarded. Starts/decisions serialize against stops.
        lock = self._session_lock(sid) if sid and "/ping" not in (self.route_path or "") else None
        if lock is not None:
            lock.acquire()
        try:
            return self._livetv_passthrough_locked(sid)
        finally:
            if lock is not None:
                self._release_session_lock(sid, lock)

    def _livetv_passthrough_locked(self, sid):
        """A livetv decision/start/ping: remember its transcode session, pass the request
        through, and roll the registration back if the sidecar rejects or never answers —
        so the session's header and segment fetches and its session-only ping/stop — none
        of which name the livetv item — pass through too instead of meeting coax's own
        (unknown-session) 404, without routing a phantom session for two hours."""
        # Registered before the response is sent (a fast client can issue its first segment
        # fetch on another connection before this thread records anything), and rolled back
        # when the sidecar rejects or never answers — no phantom session is routed for 2 h.
        # A session coax itself owns is never registered here: a livetv-marked request naming
        # it must not reroute coax's own conversion fetches to the sidecar.
        registered = bool(sid) and self.service.transcoder.get(sid) is None
        was_registered = False
        refused_other = False
        mine = None
        if registered:
            now = time.monotonic()
            # Bound to the creating client's token: follow-ups (segments/ping/stop) must
            # present the same token — a session id alone is not a credential.
            mine = (now + LIVETV_TRANSCODE_TTL, _token_hash(authmod.token_of(self.headers, self.query)),
                    self._sidecar_identity())
            with self.service._livetv_lock:
                sessions = self.service._livetv_transcodes
                # An established (unexpired, same-sidecar) session keeps its routing on a
                # failed ping; an expired or previous-destination leftover does not — this
                # call's registration is rolled back. Another client's live binding on this
                # sidecar is never overwritten: session ids are client-chosen, and rebinding
                # would hand their segments to this token (and was_registered would then
                # block the rollback restore).
                existing = sessions.get(sid)
                if existing is not None and existing[0] > now and existing[2] == mine[2] and existing[1] != mine[1]:
                    registered = False
                    refused_other = True
                else:
                    was_registered = existing is not None and existing[0] > now and existing[2] == mine[2]
                    sessions.pop(sid, None)   # reinserted at the end: dict order stays least-recently-used first
                    sessions[sid] = mine
                    if len(sessions) > 1024:   # clients that vanish without a stop: drop the expired, then the LRU
                        for old in [s for s, (until, _h, _i) in sessions.items() if until <= now] or list(sessions)[:512]:
                            sessions.pop(old, None)

        def _rollback():
            # Only this call's own registration is undone: an overlapping start that
            # registered the same session after us (newer deadline) keeps its routing.
            if registered and not was_registered:
                with self.service._livetv_lock:
                    if self.service._livetv_transcodes.get(sid) == mine:
                        self.service._livetv_transcodes.pop(sid, None)

        if refused_other:
            # Another client's live session on this sidecar: do not forward the start
            # (the sidecar would hand the session to this token, hijacking the owner's
            # tune even though the facade routing stays theirs). Ack locally, like a
            # foreign stop; the owner's segments keep routing below.
            self._answer(container())
            return 200
        try:
            status = self._passthrough(self.command)
        except Exception:
            _rollback()
            raise
        if status is not None and status >= 400:
            _rollback()
        return status

    def _foreign_transcode(self, sid, token_hash=""):
        """This transcode session is one the facade passed through for the sidecar (see _livetv_passthrough)
        for this same client token: the request is its header/segment/ping/stop traffic, still the
        sidecar's. A live one is renewed. A session coax itself owns always wins — the registry
        entry is dropped, never rerouted."""
        if not self._live_on():
            return False   # live switched off: cached sessions stop being forwarded too
        with self.service._livetv_lock:
            if self.service.transcoder.get(sid) is not None:
                self.service._livetv_transcodes.pop(sid, None)
                return False
            sessions = self.service._livetv_transcodes
            entry = sessions.get(sid)
            if entry is None:
                return False
            until, bound_hash, identity = entry
            now = time.monotonic()
            if until <= now:
                sessions.pop(sid, None)
                return False
            if identity != self._sidecar_identity():
                # Bound to another sidecar destination: never route to this one — and
                # never pop: this request may be a stale in-flight one for the old
                # destination while the entry now belongs to a newer tune on this one.
                return False
            if bound_hash != token_hash:
                return False   # another client's session (or tokenless): not yours to fetch/renew
            sessions.pop(sid, None)   # reinserted at the end (least-recently-used first, for eviction)
            sessions[sid] = (now + LIVETV_TRANSCODE_TTL, token_hash, identity)
            return True

    def _playable(self, key):
        doc = self._item(key)
        item = _metadata(doc)[0]   # one Media per title (tiers are separate titles): nothing to choose
        part = _first_part(item) if item.get("type") in PLAYABLE else None
        if part is None:
            raise Refused(404, "Not Found")
        return item, part

    def _refuse_if_vod_off(self):
        """Live-only mode (VOD off, Live TV on): local playback routes refuse outright —
        defense in depth behind the empty library snapshot, so no cached snapshot or
        direct part id can start local playback while the listener stays up for Live TV."""
        if not self.service.settings().get("enabled"):
            raise Refused(404, "Not Found")

    def h_decision(self):
        if self._livetv_request():
            return self._livetv_passthrough()
        self._refuse_if_vod_off()
        key = _key_of(self.query.get("path"))
        _item, part = self._playable(key)
        # The wait is bounded (another title's probe can hold the one probe lock for a minute). Past it the
        # decision is made without the file's facts: direct play is tried, as most apps can, and a conversion
        # is refused as "not read yet" while heavy conversion is off. Waiting longer stalled unrelated titles.
        self.service.facts.ensure(part.get("id"), wait=True)
        doc = self.library.metadata(str(key))   # again, now with the facts in it
        items = _metadata(doc)
        if not items:
            raise Refused(404, "Not Found")
        item = copy.deepcopy(items[0])
        fields = transcodemod.client_fields(self.query, self.headers)
        media0 = dict(((item.get("Media") or [{}])[0]))
        media0.setdefault("container", (part.get("container") or ""))
        direct = transcodemod.can_direct_play(self.query, fields, media0) and not self._converts_old(media0, part, fields)
        log.info("Plex: %s (%s on %s) asks to play %s (%s, %s video, %s audio%s): %s",
                 self._client_name(fields), fields.get("X-Plex-Product") or "?", fields.get("X-Plex-Platform") or "?",
                 item.get("title") or key, media0.get("container") or "?", media0.get("videoCodec") or "?",
                 media0.get("audioCodec") or "?", ", directPlay=0" if str(self.query.get("directPlay", "1")) == "0"
                 else "", "direct play" if direct else "convert")
        plays = getattr(self.service, "plays", None)
        if plays is not None and hasattr(plays, "opened_title"):
            # The viewer is on this title again: its reads are not the stray reads of a title left (a stop report
            # for it may be seconds old, when the viewer backed out and went back in).
            plays.opened_title(self.client_address[0], self._timeline_files(str(key)))
        if not direct:
            facts = self.service.facts.get(part.get("id"))
            # unknown facts: the start of the conversion refuses them while heavy conversion is off, so the
            # decision must not answer "Conversion OK" first
            unknown = facts is None and not self.service.settings().get("convert_heavy")
            the_plan = transcodemod.plan(facts or {}, self._plan_query(self._protocol()), fields)
            refused = (CONVERT_OFF if not self._converting() else UNKNOWN_OFF if unknown
                       else HEAVY_OFF if self._heavy_refused(the_plan) else None)
            if refused:
                return self._answer(container(
                    size=0, generalDecisionCode=2000, generalDecisionText=refused, directPlayDecisionCode=3000,
                    directPlayDecisionText="This app cannot play the file as it is.", transcodeDecisionCode=4005,
                    transcodeDecisionText=refused))
            return self._answer(self._conversion(item, the_plan))
        audio = self.query.get("audioStreamID")
        for index, media in enumerate(item.get("Media") or []):
            if index:
                continue
            media["selected"] = True
            for part_index, part_entry in enumerate(media.get("Part") or []):
                if part_index:
                    continue
                part_entry["decision"] = "directplay"
                part_entry["selected"] = True
                for stream in part_entry.get("Stream") or []:
                    stream["location"] = "direct"
                    if audio and stream.get("streamType") == 2:
                        stream["selected"] = str(stream.get("id")) == str(audio)
        item["Media"] = (item.get("Media") or [])[:1]
        section = _int(item.get("librarySectionID"), 0)
        session = self.query.get("X-Plex-Session-Identifier") or self.query.get("session") or ""
        self._answer(container(
            size=1, allowSync=False, identifier="com.plexapp.plugins.library", librarySectionID=section,
            librarySectionTitle=item.get("librarySectionTitle") or self._section_title(section),
            mediaTagPrefix="/system/bundle/media/flags/",
            mediaTagVersion=1, resourceSession=session, generalDecisionCode=1000,
            generalDecisionText="Direct play OK.", directPlayDecisionCode=1000,
            directPlayDecisionText="Direct play OK.", mdeDecisionCode=1000, mdeDecisionText="Direct play OK.",
            Metadata=[item]))

    def _converts_old(self, media, part, fields):
        """Settings' "convert old formats": this title goes to every app converted, whatever the app says it can play.
        Off by default. Not when conversion is off, nor when it would be a heavy one that is not allowed."""
        settings = self.service.settings()
        if settings.get("convert_old_formats") is not True or not self._converting():
            return False
        if not transcodemod.old_format(media):
            return False
        facts = self.service.facts.get(part.get("id")) or {}
        return not self._heavy_refused(transcodemod.plan(facts, self._plan_query("hls"), {}))

    def _steered(self, items):
        """Titles with their address changed to the conversion where _converts_old says so, for an app that takes the
        address and plays it without asking for a decision (a Plex app handing the title to another player)."""
        out = []
        for item in items:
            media = (item.get("Media") or [{}])[0]
            parts = media.get("Part") or []
            if item.get("type") in PLAYABLE and parts and self._converts_old(media, parts[0], {}):
                item = copy.deepcopy(item)
                part = item["Media"][0]["Part"][0]
                who = hashlib.sha1((self._client_key() or self.client_address[0]).encode()).hexdigest()[:10]
                part["key"] = "/video/:/transcode/universal/start.m3u8?" + urllib.parse.urlencode({
                    "path": "/library/metadata/%s" % item.get("ratingKey"), "protocol": "hls", "directPlay": "0",
                    "directStream": "0", "wholeTitle": "1", "session": "old-%s-%s" % (part.get("id"), who)})
            out.append(item)
        return out

    def _converting(self):
        """Converting for apps that cannot play a file as is: on unless switched off in Settings."""
        return self.service.settings().get("convert", True) is not False

    def _heavy_refused(self, the_plan):
        """A full conversion of 4K, HDR or Dolby Vision video while Settings does not allow it."""
        return bool(the_plan.get("heavy")) and not self.service.settings().get("convert_heavy")

    def _protocol(self):
        return "dash" if (self.query.get("protocol") or "").lower() == "dash" else "hls"

    def _plan_query(self, protocol):
        """The query a conversion is planned with: DASH always converts both streams (the decision and start.mpd
        must agree)."""
        query = dict(self.query, directStream="0", directStreamAudio="0") if protocol == "dash" else dict(self.query)
        index = self._audio_index()
        if index is not None:
            query["audioIndex"] = index
        return query

    def _audio_index(self):
        """The file's place (index) of the audio track to play: the one the app chose (audioStreamID is coax's id
        for it), else the one coax offers first (Settings' Audio language), else None (the file's default)."""
        key = _key_of(self.query.get("path"))
        if not key:
            return None
        wanted = str(self.query.get("audioStreamID") or "")
        audio = [s for item in _metadata(self.library.metadata(str(key))) for media in item.get("Media") or []
                 for part in media.get("Part") or [] for s in part.get("Stream") or [] if s.get("streamType") == 2]
        chosen = next((s for s in audio if wanted and str(s.get("id")) == wanted), None) or \
            next((s for s in audio if s.get("selected")), None)
        return chosen.get("index") if chosen else None

    def _client_key(self):
        """Which Plex app asks: its client identifier, else its session identifier, else its address."""
        for name in ("X-Plex-Client-Identifier", "X-Plex-Session-Identifier"):
            value = self.query.get(name) or self.headers.get(name)
            if value:
                return value
        return self.client_address[0]

    def _session_id(self):
        return transcodemod.session_id(self.query.get("session") or self.query.get("X-Plex-Session-Identifier") or "")

    def _conversion(self, item, the_plan):
        """The decision for an app that cannot play the file as it is: convert (1001), stream by stream."""
        protocol = self._protocol()
        copy_all = the_plan["video"] == "copy" and the_plan["audio"] in ("copy", None)
        decision = "copy" if copy_all else "transcode"
        video_codec = the_plan["source_video"] if the_plan["video"] == "copy" else "h264"
        audio_codec = the_plan["source_audio"] if the_plan["audio"] == "copy" else "aac"
        session = self._session_id()
        media = (item.get("Media") or [{}])[0]
        media = dict(media, selected=True, protocol=protocol, container="mp4" if protocol == "dash" else "mpegts",
                     videoCodec=video_codec, audioCodec=audio_codec if the_plan["audio"] else None)
        if the_plan["audio"] == "aac":
            media["audioChannels"] = 2
        if the_plan["video"] == "transcode":
            media.update(height=the_plan["height"], videoResolution=str(the_plan["height"]),
                         bitrate=the_plan["bitrate"])
            media.pop("width", None)
        parts = []
        for part_index, entry in enumerate(media.get("Part") or []):
            if part_index:
                continue
            entry = dict(entry, decision=decision, selected=True, protocol=protocol)
            streams = []
            _vpos = _apos = -1   # rendered positions per kind, in library order
            for stream in entry.get("Stream") or []:
                stream = dict(stream)
                kind = stream.get("streamType")
                if kind == 1:
                    _vpos += 1
                    if the_plan.get("video_pos") is not None:
                        if _vpos != the_plan["video_pos"]:
                            continue   # exactly the picked video (duplicates share its index but not its place)
                    elif str(stream.get("index")) != str(the_plan.get("video_index")) and \
                            the_plan.get("video_index") is not None:
                        continue
                    stream.update(decision=the_plan["video"], location="segments-video")
                    if the_plan["video"] == "transcode":
                        stream.update(codec="h264", height=the_plan["height"], bitrate=the_plan["bitrate"])
                elif kind == 2:
                    _apos += 1
                    if the_plan.get("audio_pos") is not None:
                        if _apos != the_plan["audio_pos"]:
                            continue   # exactly the picked audio track
                    elif str(stream.get("index")) != str(the_plan.get("audio_index")):
                        continue
                    stream.update(decision="copy" if the_plan["audio"] == "copy" else "transcode",
                                  location="segments-audio", selected=True)
                    if the_plan["audio"] == "aac":
                        stream.update(codec="aac", channels=2, bitrate=192)
                else:
                    continue   # subtitles are not converted
                streams.append(stream)
            entry["Stream"] = streams
            parts.append(entry)
        media["Part"] = parts
        item["Media"] = [media]
        section = _int(item.get("librarySectionID"), 0)
        transcode_session = {
            "key": "/transcode/sessions/" + session, "throttled": False, "complete": False, "progress": 0,
            "speed": 0, "duration": media.get("duration"), "context": "streaming", "protocol": protocol,
            "container": media["container"], "sourceVideoCodec": the_plan["source_video"],
            "sourceAudioCodec": the_plan["source_audio"], "videoDecision": the_plan["video"],
            "audioDecision": "copy" if the_plan["audio"] == "copy" else "transcode", "videoCodec": video_codec,
            "audioCodec": audio_codec, "audioChannels": 2 if the_plan["audio"] == "aac" else None,
            "transcodeHwRequested": the_plan["video"] == "transcode", "subtitleDecision": "ignore"}
        text = "Direct play not available; Conversion OK."
        return container(
            size=1, allowSync=False, identifier="com.plexapp.plugins.library", librarySectionID=section,
            librarySectionTitle=item.get("librarySectionTitle") or self._section_title(section),
            mediaTagPrefix="/system/bundle/media/flags/", mediaTagVersion=1, resourceSession=session,
            generalDecisionCode=1001, generalDecisionText=text, directPlayDecisionCode=3000,
            directPlayDecisionText="App cannot direct play this item. Direct play is disabled.",
            transcodeDecisionCode=1001, transcodeDecisionText=text, mdeDecisionCode=1000,
            mdeDecisionText="Conversion OK.", TranscodeSession=transcode_session, Metadata=[item])

    def _client_name(self, fields):
        return fields.get("X-Plex-Device-Name") or fields.get("X-Plex-Product") or self.client_address[0]

    def _started_conversion(self, sid, viewer, client_id, kind=None):
        """True when this request comes from whoever started conversion `sid`: the same token (by its hash), else the
        same Plex app at the same address. Segment addresses carry no token: then the same address. When a token
        is sent and an owner is recorded, a mismatched token needs the same app at the same address AND a token
        the sidecar still honors (Dec 2026 review): behind one NAT the client-supplied identifier alone let a
        revoked household member spoof the owner's app; a re-signed-in owner (new token, same app) still works.
        With a token and a kind, the grant must also cover that kind (ping/stop/start parity with file fetches)."""
        token = authmod.token_of(self.headers, self.query)
        address = self.client_address[0]
        if not token:
            ok = address == viewer
        else:
            owner = self.service.conversion_owner(sid)
            if owner is not None and owner == authmod.token_hash(token):
                ok = True
            elif address != viewer or self._client_key() != (client_id or viewer):
                ok = False
            elif owner is None:
                ok = True
            else:
                try:
                    ok = bool(self.service.auth.authorize(token).valid)
                except authmod.Unavailable:
                    ok = False
        return ok and (kind is None or not token or self._kind_allowed({"type": kind}))

    def h_transcode_start(self, extension):
        if self._livetv_request():
            return self._livetv_passthrough()
        self._refuse_if_vod_off()
        key = _key_of(self.query.get("path"))
        item, part = self._playable(key)
        sid = self._session_id()
        if not sid:
            raise Refused(400, "no session")
        info = self.library.part(int(part.get("id")))
        if not info:
            raise Refused(404, "Not Found")
        facts = self.service.facts.ensure(part.get("id"), wait=True)
        if facts is None and not self.service.settings().get("convert_heavy"):
            # Unknown source (the bounded probe wait ran out, or the read failed): plan({}) reads as light and
            # would bypass the convert_heavy refusal on a possibly-4K/HDR/DV title. Unknown counts as heavy
            # while heavy conversion is off (CodeRabbit review, PR #43), and says so: it is not known to be 4K.
            raise Refused(403, UNKNOWN_OFF)
        facts = facts or {}
        fields = transcodemod.client_fields(self.query, self.headers)
        protocol = "dash" if extension == "mpd" else "hls"
        the_plan = transcodemod.plan(facts, self._plan_query(protocol), fields)
        if not self._converting():
            raise Refused(403, CONVERT_OFF)
        if self._heavy_refused(the_plan):
            raise Refused(403, HEAVY_OFF)
        offset = max(float(_num(self.query.get("offset")) or 0.0), 0.0)
        title = item.get("title") or info.get("title") or "a title"
        if item.get("grandparentTitle"):
            title = "%s %s" % (item["grandparentTitle"], title)
        running = self.service.transcoder.get(sid)
        if running is not None and not self._started_conversion(sid, running.viewer, running.client_id, kind=item.get("type")):
            raise Refused(404, "Not Found")   # someone else's: never restarted or taken over
        self._refuse_if_vod_off()   # rechecked after the long facts probe: VOD may have switched off during it
        self.service.own_conversion(sid, authmod.token_of(self.headers, self.query))
        session = self.service.transcoder.start(
            sid, self.service.vod_url(info), self.client_address[0], the_plan, protocol, offset, title,
            self._client_name(fields), item.get("type"), facts.get("duration"), client_id=self._client_key(),
            whole=self.query.get("wholeTitle") == "1")
        if protocol == "hls":
            # the app reads index.m3u8 next; it waits there for ffmpeg's first segment
            return self._send(200, transcodemod.master_playlist(session), "application/vnd.apple.mpegurl",
                              (("Cache-Control", "no-cache"),))
        self._send(200, transcodemod.static_manifest(session), "application/dash+xml",
                   (("Cache-Control", "no-cache"),))

    def h_transcode_file(self, sid, _stream, name):
        token = authmod.token_of(self.headers, self.query)
        if token:
            # Authorize first, livetv segments included: a token the sidecar no longer
            # honors (or auth unavailable) must not ride the registry passthrough or
            # renew it — the registry binding alone is not re-authorization.
            self._authorize()
        if self._foreign_transcode(sid, _token_hash(token)):
            # The registering client's own segment traffic (token-bound at registration):
            # forwarded to the sidecar, which serves its session.
            return self._passthrough(self.command)
        if not self.service.settings().get("enabled"):
            # VOD off (live-only listener): local conversions are not served or revived
            # either — the empty library snapshot only stops new ones from starting.
            raise Refused(404, "Not Found")
        transcoder = self.service.transcoder
        session = transcoder.get(sid)
        if session is None:
            chunk = re.match(r"^chunk-\d+-(\d+)\.m4s$", name)
            session = transcoder.revive(
                sid, self.client_address[0], number=int(chunk.group(1)) if chunk else None,
                allowed=lambda args: (self._converting() and not self._heavy_refused(args["the_plan"])
                                      and self._started_conversion(sid, args["viewer"], args.get("client_id"))
                                      and (not token or self._kind_allowed({"type": args["kind"]}))))
        if session is None:
            raise Refused(404, "Not Found")
        if not self._started_conversion(sid, session.viewer, session.client_id):
            raise Refused(404, "Not Found") if token else Refused(401, "Unauthorized")
        if token and not self._kind_allowed({"type": session.kind}):
            raise Refused(404, "Not Found")
        session.touch()
        if name == "index.m3u8" and session.protocol == "hls":
            body = transcoder.hls_index(session)
            session.touch()
            if body is None:
                raise Refused(404, "Not Found")
            return self._send(200, body, "application/vnd.apple.mpegurl", (("Cache-Control", "no-cache"),))
        elif name == "manifest.mpd" and session.protocol == "dash":
            path = transcoder.wait_for(session, name, lambda p: os.path.getsize(p) > 0)
            if path is not None:
                body = transcodemod.dash_manifest(session, _read_text(path)).encode("utf-8")
                return self._send(200, body, "application/dash+xml", (("Cache-Control", "no-cache"),))
            content_type = "application/dash+xml"
        elif session.protocol == "dash" and re.match(r"^chunk-\d+-\d+\.m4s$", name):
            rep, number = re.match(r"^chunk-(\d+)-(\d+)\.m4s$", name).groups()
            path = transcoder.dash_segment(session, rep, int(number))
            content_type = "video/iso.segment"
        elif session.protocol == "hls" and name.endswith(".ts"):
            path = transcoder.hls_segment(session, name)
            content_type = "video/mp2t"
        elif name.endswith((".ts", ".m4s")):
            path = transcoder.wait_for(session, name, transcoder.segment_ready(session, name))
            content_type = "video/mp2t" if name.endswith(".ts") else "video/iso.segment"
        else:
            raise Refused(404, "Not Found")
        session.touch()
        if path is None:
            raise Refused(404, "Not Found")
        with open(path, "rb") as handle:
            body = handle.read()
        self._send(200, body, content_type, (("Cache-Control", "no-cache"),))

    def h_transcode_ping(self):
        if self._livetv_request():
            return self._livetv_passthrough()
        sid = self._session_id()
        if self._foreign_transcode(sid, _token_hash(authmod.token_of(self.headers, self.query))):
            return self._passthrough(self.command)
        session = self.service.transcoder.get(sid)
        # VOD off (live-only listener): a local conversion's segments are already refused,
        # and its ping must not keep renewing the idle clock either — it winds down unused.
        if session is not None and self.service.settings().get("enabled") and \
                self._started_conversion(sid, session.viewer, session.client_id, kind=session.kind):
            session.touch()
        self._answer(container())

    def _livetv_stop(self, sid):
        """Forward a livetv transcode stop; forget the session only once the sidecar confirms
        it stopped (or is already gone). A transport failure raises before that, keeping the
        routing so the client's retry — and its segment fetches — still reach the session.
        Another client's live session is neither forwarded-to nor forgotten: the stop is
        acknowledged locally and the owner's routing stands. Serialized per session id
        against starts (see _session_lock), so a delayed stop cannot land on the sidecar
        after a replacement tune for the same id has started there."""
        lock = self._session_lock(sid) if sid else None
        if lock is not None:
            lock.acquire()
        try:
            mine = _token_hash(authmod.token_of(self.headers, self.query))
            identity = self._sidecar_identity()
            with self.service._livetv_lock:
                entry = self.service._livetv_transcodes.get(sid)
                if entry is not None and entry[0] > time.monotonic() and entry[2] != identity:
                    # Bound to another sidecar: forward nothing to this one — and pop
                    # nothing: a stale stop for the old destination must not erase a
                    # newer binding registered under the same session id.
                    self._answer(container())
                    return 200
                if entry is not None and entry[0] > time.monotonic() and entry[1] != mine:
                    self._answer(container())
                    return 200
            status = self._passthrough(self.command)
            if status is None or status < 400 or status == 404:
                with self.service._livetv_lock:
                    # Pop by sid+token+identity (not tuple equality): segment renewals
                    # rewrite the deadline mid-stop and must not resurrect the entry. A
                    # replacement tune cannot have registered meanwhile — the session
                    # lock is held across this stop — so this cannot pop its entry.
                    current = self.service._livetv_transcodes.get(sid)
                    if current is not None and current[1] == mine and current[2] == identity:
                        self.service._livetv_transcodes.pop(sid, None)
            return status
        finally:
            if lock is not None:
                self._release_session_lock(sid, lock)

    def h_transcode_stop(self):
        if self._livetv_request():
            return self._livetv_stop(self._session_id())
        sid = self._session_id()
        if self._foreign_transcode(sid, _token_hash(authmod.token_of(self.headers, self.query))):
            return self._livetv_stop(sid)
        session = self.service.transcoder.get(sid)
        if session is None or self._started_conversion(sid, session.viewer, session.client_id, kind=session.kind):
            self.service.transcoder.stop(sid)
        self._answer(container())

    def h_part(self, part_id):
        self._refuse_if_vod_off()
        info = self.library.part(int(part_id))
        if not info:
            raise Refused(404, "Not Found")
        if not self._kind_allowed({"type": "movie" if info.get("kind") == "m" else "episode"}):
            raise Refused(404, "Not Found")
        vod_base = os.environ.get("COAX_PLEX_VOD_BASE", "").rstrip("/")
        if vod_base:   # test only (see the top of this file): hand the player to another coax's /vod/
            self.send_response(302)
            self.send_header("Location", "%s/vod/%s/%s/%s.%s" % (vod_base, info["provider_id"], info["kind"],
                                                                 info["item_id"], info.get("ext") or "mkv"))
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        plays = self.service.plays
        if plays is None:
            raise Refused(503, "video on demand is not running")
        self.service._viewers.add(self.client_address[0])
        try:
            self.connection.settimeout(60)   # like /vod/: a vanished player must not hold the line
        except OSError:
            pass
        plays.serve(self, info["provider_id"], info["kind"], str(info["item_id"]), info.get("ext") or "mkv",
                    title=info.get("title"))

    def _queue_doc(self, queue_id, selected, context_key):
        doc = self.library.metadata(selected)
        items = _metadata(doc)
        if not items:
            raise Refused(404, "Not Found")
        queue = [items[0]]
        show = items[0].get("grandparentRatingKey") if items[0].get("type") == "episode" else None
        if show:
            # An episode plays on into the next ones (the app's "next episode"): the show's episodes from it on.
            try:
                every = _metadata(self.library.grandchildren(str(show), None, None))
            except Exception as exc:  # noqa: BLE001 - the queue still holds the episode picked
                log.warning("Plex: the episodes after %s could not be listed: %s", selected, exc)
                every = []
            keys = [str(e.get("ratingKey")) for e in every]
            if str(selected) in keys:
                at = keys.index(str(selected))
                queue = [items[0]] + every[at + 1:at + QUEUE_AHEAD]
        listed = [dict(entry, playQueueItemID=n + 1) for n, entry in enumerate(self._steered(queue))]
        return container(size=len(listed), identifier="com.plexapp.plugins.library", playQueueID=queue_id,
                         playQueueSelectedItemID=1, playQueueSelectedItemOffset=0,
                         playQueueSelectedMetadataItemID=str(selected), playQueueShuffled=False,
                         playQueueSourceURI="library://x/item/" + urllib.parse.quote("/library/metadata/" + context_key, safe=""),
                         playQueueTotalCount=len(listed), playQueueVersion=1, Metadata=listed)

    def _livetv_queue(self, queue_id, token_hash=""):
        """The sidecar's own queue id for a facade-visible livetv queue id, or None.

        Clients only ever see visible ids, allocated from the same counter as coax's local
        VOD queues (h_queue_create translates the sidecar's id onto one), so the two
        backends' queues share no namespace and neither can shadow the other. The mapping
        is bound to the creating client's token, like the transcode sessions."""
        if not self._live_on():
            return None
        try:
            numeric = int(queue_id)
        except (TypeError, ValueError):
            return None
        now = time.monotonic()
        with self.service._livetv_lock:
            entry = self.service._livetv_queues.get(numeric)
            if entry is None:
                return None
            until, bound_hash, sidecar_id, identity = entry
            if until <= now:
                self.service._livetv_queues.pop(numeric, None)
                return None
            if identity != self._sidecar_identity():
                # Bound to another sidecar destination: never address this one with the
                # old raw id — and never pop: a stale in-flight request for the old
                # destination must not erase a newer binding under the same visible id.
                return None
            if bound_hash != token_hash:
                return None   # another client's queue (or tokenless): not yours to follow up
            self.service._livetv_queues.pop(numeric, None)   # renew: a queue in use stays routed
            self.service._livetv_queues[numeric] = (now + LIVETV_TRANSCODE_TTL, token_hash, sidecar_id, identity)
        return sidecar_id

    def _queue_passthrough(self, visible_id, sidecar_id):
        """A livetv queue follow-up: pass it through with the sidecar's own id in the path,
        and translate the id back in the answer body (queue answers are small, so the
        bounded capture is safe for GET/PUT/DELETE alike)."""
        path = re.sub(r"^(/playQueues/)\d+", r"\g<1>%d" % sidecar_id, self.route_path or "", count=1)
        self._queue_translation = (sidecar_id, visible_id)
        return self._passthrough(self.command, capture_body=True, path=path,
                                 on_captured=lambda body: _queue_id_rewrite(body, sidecar_id, visible_id))

    def h_queue_create(self):
        if self._livetv_request():
            def _remember(body):
                sidecar_id = _sidecar_queue_id(body)
                if sidecar_id is None:
                    # Fail closed: a successful create we cannot translate would hand the
                    # client the sidecar's raw id with no registry entry — its follow-ups
                    # would 404 locally or shadow a local queue. Refuse instead.
                    raise Refused(502, "the Plex sidecar did not answer")
                # The client sees a facade-visible id from coax's own queue counter, never
                # the sidecar's raw id: the two backends allocate independently and their
                # raw ids can collide (a local VOD queue at the same number would shadow
                # this live queue's follow-ups). The mapping lives only in this registry.
                visible_id = self.service.queues.allocate()
                now = time.monotonic()
                bound = _token_hash(authmod.token_of(self.headers, self.query))
                with self.service._livetv_lock:
                    queues = self.service._livetv_queues
                    queues.pop(visible_id, None)
                    queues[visible_id] = (now + LIVETV_TRANSCODE_TTL, bound, sidecar_id,
                                          self._sidecar_identity())
                    if len(queues) > 1024:   # undeleted queues must not accumulate forever
                        for old in [q for q, (u, _h, _s, _i) in queues.items() if u <= now] or list(queues)[:512]:
                            queues.pop(old, None)
                self._queue_translation = (sidecar_id, visible_id)   # _passthrough rewrites Location with it
                return _queue_id_rewrite(body, sidecar_id, visible_id)

            status, _body = self._passthrough(self.command, capture_body=True, on_captured=_remember)
            return status
        self._refuse_if_vod_off()   # before any title resolution or facts probe touches a VOD stream
        uri_key = _key_of(self.query.get("uri"))
        chosen = _key_of(self.query.get("key")) or uri_key or self._first_of_list(self.query.get("uri"))
        if not chosen:
            raise Refused(400, "no title to play")
        doc = self._item(chosen)
        item = _metadata(doc)[0]
        if item.get("type") == "show":
            first = _metadata(self.library.grandchildren(str(chosen), 0, 1))
            chosen = str(first[0]["ratingKey"]) if first else ""
        elif item.get("type") == "season":
            first = _metadata(self.library.metadata(str(chosen), children=True))
            chosen = str(first[0]["ratingKey"]) if first else ""
        if not chosen:
            raise Refused(404, "Not Found")
        _played, part = self._playable(chosen)
        # A title played for the first time: the app reads the queue's answer to choose between playing the file and
        # asking for a conversion, and asks for a conversion of a file it knows nothing about. Browsing reads no file,
        # so this is where it is read: the one moment the viewer has said to play it. Kept afterward, as ever.
        self.service.facts.read_before_play(part.get("id"))
        context_key = uri_key or chosen
        queue_id = self.service.queues.create(chosen, context_key)
        self._answer(self._queue_doc(queue_id, chosen, context_key))

    def _first_of_list(self, uri):
        """A play queue made from a collection or a whole library (Play or Shuffle on it): the title to start with,
        the first one, or a random one when the app shuffles. The queue holds that title."""
        text = urllib.parse.unquote(uri or "")
        match = re.search(r"/library/(?:collections/(\d+)|sections/(\d+)/all)", text)
        if not match:
            return ""
        if match.group(1):
            page = lambda at: self.library.metadata(match.group(1), children=True, start=at, size=1)  # noqa: E731
        else:
            sid = self._need_section(match.group(2))
            page = lambda at: self.library.section_all(sid, at, 1)  # noqa: E731
        first = page(0)
        total = _int(((first or {}).get("MediaContainer") or {}).get("totalSize"), 0)
        if str(self.query.get("shuffle") or "0") == "1" and total > 1:   # any title of the whole list
            first = page(random.randrange(total))
        items = _metadata(first)
        return str(items[0].get("ratingKey") or "") if items else ""

    def h_queue(self, queue_id):
        sidecar_id = self._livetv_queue(queue_id, _token_hash(authmod.token_of(self.headers, self.query)))
        if sidecar_id is not None:
            return self._queue_passthrough(int(queue_id), sidecar_id)
        queue = self.service.queues.get(int(queue_id))
        if queue is None:
            raise Refused(404, "Not Found")
        self._playable(queue[0])
        self._answer(self._queue_doc(int(queue_id), queue[0], queue[1]))

    def _state_key(self):
        key = self.query.get("ratingKey") or _key_of(self.query.get("key")) or self.query.get("key") or ""
        if not key.isdigit():
            return None
        try:
            item, _part = self._playable(key)
        except Refused:
            return None
        return str(item.get("ratingKey") or key)   # the title's own key, as for a scrobble

    def _timeline_files(self, key):
        """The files of the title a timeline names, as vodproxy.Plays.stop_viewer takes them: every version, since a
        timeline does not say which one plays. None when it names no title that can be found."""
        if key is None:
            return None
        try:
            media = _metadata(self._item(key))[0].get("Media") or []
        except Refused:
            return None
        parts = [self.library.part(int(part["id"])) for m in media for part in m.get("Part") or [] if part.get("id")]
        return [(p["provider_id"], p["kind"], p["item_id"]) for p in parts if p] or None

    def h_progress(self):
        """/:/progress: an app saving where it is in a title (or 0 to start over). Only the resume point changes:
        unlike a timeline it says nothing about the player, so no conversion or connection is touched."""
        if self._livetv_ref_on(self.query.get("key")):
            return self._passthrough(self.command)
        key = self._state_key()
        if key is not None:
            time_ms = _int(self.query.get("time")) or 0
            if time_ms > 0:
                self.service.views.timeline(key, "playing", time_ms, _int(self.query.get("duration")) or None)
            else:
                self.service.views.forget_place(key)
        self.h_ack()

    def _livetv_state_report(self):
        """A scrobble/unscrobble/remove-from-continue naming a livetv item: forward it live-on
        (like progress/timeline), ack locally live-off. True when handled here."""
        if not any(_is_livetv_ref(self.query.get(name)) for name in ("key", "uri", "ratingKey")):
            return False
        if self._live_on():
            self._passthrough(self.command)
        else:
            self._answer(container())
        return True

    def h_remove_continue(self):
        """Remove from Continue Watching: the title's resume point goes, its watched count stays."""
        if self._livetv_state_report():
            return
        key = self._state_key()
        if key is not None:
            self.service.views.forget_place(key)
        self.h_ack()

    def h_timeline(self):
        if _is_livetv_ref(self.query.get("key")):
            if self._live_on():
                return self._passthrough(self.command)
            # A late livetv event with live switched off: acknowledge it and touch
            # nothing local (the owned stopped handling would stop_viewer the client,
            # potentially killing a VOD conversion it started since).
            return self._answer(container())
        key = self._state_key()
        if key is not None:
            self.service.views.timeline(key, self.query.get("state"), _int(self.query.get("time")),
                                        _int(self.query.get("duration")))
        ip, client = self.client_address[0], self._client_key()
        if self.query.get("state") in ("playing", "paused", "buffering"):
            self.service._viewers.add(ip)
            self.service.transcoder.touch_viewer(ip, client)
        if self.query.get("state") in ("playing", "buffering"):
            self.service.transcoder.resume_viewer(ip, client)   # a paused HLS conversion goes on
        if self.query.get("state") == "paused":
            # Paused holds no provider line: the conversion stops (its pieces stay), and a direct play gives its line
            # back soon after its reads stop (app_paused). The player's own requests are never ended for a pause,
            # however long: a server with the file on its disk leaves them open, and the player reads on from them, or
            # asks elsewhere in the file (it was scrubbed while paused), when it plays on. Ending the play here cut
            # those answers part way, again on every paused report, so a fast-forward made while paused was cut too.
            self.service.transcoder.pause_viewer(ip, client)
            with self.service._paused_lock:
                self.service._paused[client or ip] = time.monotonic()
                while len(self.service._paused) > 256:
                    self.service._paused.pop(next(iter(self.service._paused), None), None)
            plays = getattr(self.service, "plays", None)
            if plays is not None and hasattr(plays, "app_paused"):   # its line goes back soon after the reads stop
                plays.app_paused(self.client_address[0], self._timeline_files(key))
        else:
            with self.service._paused_lock:
                was_paused = self.service._paused.pop(client or ip, None) is not None
            if was_paused:
                plays = getattr(self.service, "plays", None)
                if plays is not None and hasattr(plays, "app_paused"):
                    plays.app_paused(self.client_address[0], self._timeline_files(key), paused=False)
        if self.query.get("state") == "stopped":
            # The player closed: its conversion and its provider line go at once, not after the idle wait. Only the
            # title it names: the report can arrive after the next title started. An unknown or
            # livetv-shaped title resolves to no files and stops NOTHING local — never every
            # conversion/play this viewer has (the next title may already be playing).
            plays = getattr(self.service, "plays", None)
            files = self._timeline_files(key)
            if files:
                self.service.transcoder.stop_titles(ip, client, [
                    "/vod/%s/%s/%s." % (pid, "e" if kind in ("e", "episode") else "m", item) for pid, kind, item in files])
                if plays is not None and hasattr(plays, "stopped_title"):
                    # The title ends now, whichever player reads it (Strimr hands it to Native Player and reports the
                    # stop when the viewer backs out), and that player's stray reads of it are refused.
                    plays.stopped_title(self.client_address[0], files)
                if plays is not None and hasattr(plays, "stop_idle"):
                    plays.stop_idle(self.client_address[0], files=files)
        self._answer(container())

    def _state_keys(self):
        """The title a scrobble names, or every episode of the show or season it names (Mark as Played on a show)."""
        key = self.query.get("ratingKey") or _key_of(self.query.get("key")) or self.query.get("key") or ""
        if not key.isdigit():
            return []
        try:
            item = _metadata(self._item(key))[0]
        except Refused:
            return []
        if item.get("type") in PLAYABLE:   # the title's own key: an app may name another version's old one
            return [str(item["ratingKey"])] if _first_part(item) is not None else []
        if item.get("type") in ("show", "season"):
            leaves = _metadata(self.library.grandchildren(key, None, None))
            return [str(e["ratingKey"]) for e in leaves if e.get("type") == "episode" and e.get("ratingKey")]
        return []

    def h_scrobble(self):
        if self._livetv_state_report():
            return
        self.service.views.scrobble(*self._state_keys())
        self._answer(container())

    def h_unscrobble(self):
        if self._livetv_state_report():
            return
        self.service.views.unscrobble(*self._state_keys())
        self._answer(container())

    # -- everything else: the sidecar
    def _passthrough(self, method, capture_body=False, on_captured=None, path=None):
        base = self._sidecar_identity()
        if not base:
            raise Refused(503, "the Plex sidecar address is not set")
        url = base + (path or self.route_path) + ("?" + self.raw_query if self.raw_query else "")
        want, got = urllib3.util.parse_url(base), urllib3.util.parse_url(url)
        if (got.scheme, got.host, got.port, got.auth) != (want.scheme, want.host, want.port, None):
            raise Refused(400, "Bad Request")   # only ever the sidecar
        try:
            # No token is checked here: this path is only safe while the sidecar itself refuses strangers.
            self.service.auth.check_closed()
        except authmod.Unavailable:
            raise Refused(503, "Authorization service unavailable") from None
        headers = {k: self.headers[k] for k in FORWARD_HEADERS if self.headers.get(k)}
        headers.update({k: v for k, v in self.headers.items() if k.lower().startswith("x-plex-")})
        try:
            resp = self.service.http.request(method, url, headers=headers, data=self.body or None, stream=True,
                                             allow_redirects=False, timeout=(5, 60))
        except requests.RequestException as exc:
            log.warning("Plex: the sidecar did not answer %s %s (%s)", method, self.route_path, exc.__class__.__name__)
            raise Refused(502, "the Plex sidecar did not answer")
        try:
            self.send_response(resp.status_code)
            for key, value in COMMON_HEADERS:
                if key not in resp.headers:
                    self.send_header(key, value)
            pending_location = None
            for key in RETURN_HEADERS:
                if key == "Set-Cookie":
                    _raw = getattr(resp, "raw", None)
                    _cookies = _raw.headers.getlist("Set-Cookie") if _raw is not None and hasattr(_raw.headers, "getlist") else []
                    if not _cookies and resp.headers.get("Set-Cookie"):
                        _cookies = [resp.headers["Set-Cookie"]]
                    for cookie in _cookies:   # every cookie, not just the first
                        self.send_header(key, cookie)
                    continue
                value = resp.headers.get(key)
                if value:
                    if key == "Location":
                        value = _rewritten_location(
                            value, base, (self.headers.get("Host") or "").strip(),
                            "https" if isinstance(getattr(self, "connection", None), ssl.SSLSocket) else "http")
                        if capture_body and on_captured is not None:
                            # Held until the captured body is translated: a queue create's
                            # Location naming the raw sidecar id must carry the visible id
                            # (set via _queue_translation by the capture callback) or the
                            # client follows it around the registry entirely.
                            pending_location = value
                            continue
                    self.send_header(key, value)
            # Every other X-Plex-* answer header rides along too: the livetv tune answer's
            # X-Plex-Activity is what a client waits on ("No activity" without it), and
            # dropping response headers the client reads breaks passthrough calls silently.
            sent = {key.lower() for key, _value in COMMON_HEADERS} | {key.lower() for key in RETURN_HEADERS}
            for key, value in resp.headers.items():
                if key.lower().startswith("x-plex-") and key.lower() not in sent:
                    self.send_header(key, value)
                    sent.add(key.lower())
            length = resp.headers.get("Content-Length")
            encoded = resp.headers.get("Content-Encoding") not in (None, "", "identity")
            captured = None
            if capture_body:
                # Bounded read (play queue creates are small): an oversized or broken
                # sidecar answer is a clean 502 — headers are still only buffered here,
                # so clearing them makes the dispatcher's error answer the only status line.
                buf = bytearray()
                try:
                    for chunk in resp.iter_content(64 * 1024):
                        buf += chunk
                        if len(buf) > 1024 * 1024:
                            self._headers_buffer = []
                            raise Refused(502, "the Plex sidecar did not answer")
                except requests.RequestException:
                    self._headers_buffer = []
                    raise Refused(502, "the Plex sidecar did not answer")
                captured = bytes(buf)
                if on_captured is not None and resp.status_code < 400:
                    # Before anything reaches the client: no follow-up can race it. A bytes
                    # return replaces the captured body (queue-id translation). A Refused
                    # here (an untranslatable success) fails closed with a clean error.
                    try:
                        replaced = on_captured(captured)
                    except Refused:
                        self._headers_buffer = []
                        raise
                    if isinstance(replaced, (bytes, bytearray)):
                        captured = bytes(replaced)
            if pending_location is not None:
                pair = getattr(self, "_queue_translation", None)
                if pair:
                    pending_location = _queue_location_rewrite(pending_location, pair[0], pair[1])
                self.send_header("Location", pending_location)
            if captured is not None:
                self.send_header("Content-Length", str(len(captured)))
            elif length and not encoded and method != "HEAD":
                self.send_header("Content-Length", length)
            elif method == "HEAD":
                if length:
                    self.send_header("Content-Length", length)
            else:
                self.close_connection = True   # length unknown (or decompressed): the end of the body is the close
                self.send_header("Connection", "close")
            self.end_headers()
            if captured is not None:
                if method != "HEAD":
                    self.wfile.write(captured)
                return resp.status_code, captured
            if method != "HEAD":
                try:
                    for chunk in resp.iter_content(64 * 1024):
                        self.wfile.write(chunk)
                except (requests.RequestException, OSError) as exc:
                    # Headers (and maybe body bytes) are already on the wire: abort the
                    # connection instead of letting _dispatch emit a second 500 response
                    # into the middle of this body.
                    self.close_connection = True
                    log.warning("Plex: sidecar body broke mid-stream on %s %s: %s",
                                method, self.route_path, exc.__class__.__name__)
            return resp.status_code
        finally:
            resp.close()


def _flatten_results(doc):
    """Every Metadata entry in a search answer, whether in Hubs, SearchResults or a flat list."""
    box = (doc or {}).get("MediaContainer") or {}
    items = list(box.get("Metadata") or [])
    for hub in box.get("Hub") or []:
        items.extend(hub.get("Metadata") or [])
        items.extend(hub.get("Directory") or [])
    for result in box.get("SearchResult") or []:
        if result.get("Metadata"):
            items.append(result["Metadata"])
    return items


# ---------------------------------------------------------------- listener

class PlexHTTPSServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 64

    def __init__(self, address, service):
        self.service = service
        super().__init__(address, PlexHandler)

    def server_bind(self):
        import socketserver   # skip HTTPServer's reverse DNS lookup of the host name, as coax's own server does
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = port

    def finish_request(self, request, client_address):
        # The handshake runs here, in the connection's own thread, so a slow client never holds up accept().
        context = self.service.certs.context()
        if context is None:
            return
        try:
            request.settimeout(HANDSHAKE_TIMEOUT)
            conn = context.wrap_socket(request, server_side=True)
        except (ssl.SSLError, OSError) as exc:
            if os.environ.get("COAX_PLEX_DEBUG"):
                log.info("Plex debug: TLS handshake from %s failed: %s", client_address[0], exc)
            return
        try:
            self.RequestHandlerClass(conn, client_address, self)
        finally:
            try:
                conn.close()
            except OSError:
                pass

    def handle_error(self, request, client_address):
        import sys
        if isinstance(sys.exc_info()[1], (OSError, ssl.SSLError)):
            return
        log.exception("Plex: unhandled error from %s", client_address[0] if client_address else "?")


# ---------------------------------------------------------------- the service

class PlexService:
    """Owns the facade: listener, auth, facts, watched state. main starts it; config changes are followed."""

    def __init__(self, get_config, data_dir, plays=None, library=None, prober=playback.ffprobe, session=None,
                 host=""):
        self.get_config = get_config
        self.plays = plays
        self.library = library
        self.host = host
        self.http = session or requests.Session()
        self.http.trust_env = False
        self.artwork_http = _artwork_session()
        cache = os.path.join(data_dir, "cache")
        self.certs = tlsmod.CertStore(lambda: self.settings().get("identity_dir") or DEFAULT_IDENTITY_DIR)
        self.auth = authmod.Authorizer(self.identity_url, session=self.http)
        self.facts = playback.Facts(os.path.join(cache, "plex-facts.json"), prober=prober, url_for=self._probe_url,
                                    resolve=self._part, after=self._probe_done)
        self.views = playback.ViewState(os.path.join(cache, "plex-viewstate.json"))
        self.queues = playback.PlayQueues()
        self.transcoder = transcodemod.Transcoder(os.path.join(cache, "plex-transcode"))
        self.data_dir = data_dir
        self._shrinking = threading.BoundedSemaphore(3)   # pictures shrunk at once
        self._fetching = threading.BoundedSemaphore(IMAGE_FETCHES)
        self._owners = collections.OrderedDict()   # conversion session id -> hash of the token that started it
        self._owners_lock = threading.Lock()
        self.detail_gate = DetailGate()
        self._paused = {}   # client (or address) -> when it last reported paused
        self._paused_lock = threading.Lock()   # guards _paused: timeline handlers run concurrently
        self._livetv_transcodes = {}   # sidecar transcode session id -> (deadline, token hash, sidecar identity):
        # its segment, header, ping and stop requests name no livetv ref, so they pass
        # through by this registry alone; a changed sidecar destination invalidates entries
        self._livetv_lock = threading.Lock()   # guards those registries: handler threads share them concurrently
        self._livetv_session_locks = {}   # session id -> Lock serializing its start/stop passthroughs
        self._livetv_session_lock_refs = {}   # session id -> handed-out count: only zero-ref locks are evictable
        self._livetv_queues = {}   # facade-visible queue id -> (deadline, token hash, sidecar queue id, identity):
        # livetv creates through this facade, translated onto coax's queue counter so the
        # sidecar's raw ids never collide with local VOD queues (bounded/TTL, _livetv_lock)
        self._images_made = 0
        self.connector = connectmod.Connector(self.settings, data_dir, on_done=self._connected,
                                              get_config=self.get_config, on_disconnect=self._disconnected)
        self.metadata = metamod.MetadataSync(os.path.join(cache, "plex-metadata.json"), self._details_token,
                                             client_id=connectmod.client_id(data_dir))
        self._httpd = None
        self._port = None
        self._viewers = set()           # addresses that played through this listener, ended when it closes
        self._vod_was_on = True         # last reconcile's VOD switch: live-only stops fire on the transition only
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stopping = threading.Event()
        self._refresh = threading.Event()
        self._thread = None
        self._version = (None, 0.0)
        self._sections = (None, 0.0)
        self._sidecar = (None, 0.0)
        self.auth_warned = -1e9
        self._advertised = ("", True)   # (address last set on the sidecar or tried, whether it worked)
        self.reason = "not started"

    # -- settings
    def settings(self):
        plex = (self.get_config() or {}).get("plex")
        return plex if isinstance(plex, dict) else {}

    def identity_url(self):
        url = (self.settings().get("identity_url") or "").strip().rstrip("/")
        return url if url.startswith(("http://", "https://")) else ""

    def identity(self):
        self.certs.context()   # refreshes the identity with the certificate, at most every few seconds
        return self.certs.identity

    def render_xml(self, doc):
        render = None
        if self.library is not None:
            module = importlib.import_module(type(self.library).__module__)
            render = getattr(module, "to_xml", None)
        return (render or to_xml)(doc)

    def version(self):
        """The sidecar's own version (apps decide features by it), asked at most every 10 minutes."""
        value, asked = self._version
        if value is None or time.monotonic() - asked > 600:
            value = value or FALLBACK_VERSION
            base = self.identity_url()
            if base:
                try:
                    resp = self.http.get(base + "/identity", headers={"Accept": "application/xml"}, timeout=3)
                    found = ET.fromstring(resp.content).get("version") if resp.status_code == 200 else None
                    value = found or value
                except (requests.RequestException, ET.ParseError):
                    pass
            self._version = (value, time.monotonic())
        return value

    # -- media facts
    def _part(self, part_id):
        return self.library.part(part_id) if self.library is not None else None

    def _probe_url(self, info):
        port = int(((self.get_config() or {}).get("server") or {}).get("port") or 7780)
        base = os.environ.get("COAX_PLEX_VOD_BASE", "").rstrip("/") or "http://127.0.0.1:%d" % port
        return "%s/vod/%s/%s/%s.%s" % (base, info["provider_id"], info["kind"],
                                                         info["item_id"], info.get("ext") or "mkv")

    def vod_url(self, info):
        """coax's own /vod/ address of a part, for the converter: one counted provider line, like any play."""
        return self._probe_url(info)

    def _probe_done(self, info):
        if self.plays is not None and hasattr(self.plays, "stop_idle"):
            self.plays.stop_idle("127.0.0.1", info.get("provider_id"))

    def small_image(self, url, wide=False):
        """(bytes, content type) of a title's picture at a size an app can show many of: a poster at most
        POSTER_WIDTH wide, a backdrop at most BACKDROP_WIDTH. Shrunk once (ffmpeg) and kept in
        <data>/cache/plex-images; a small picture is passed as it is. Raises Refused like fetch_image."""
        width = BACKDROP_WIDTH if wide else POSTER_WIDTH
        name = hashlib.sha256(("%d %s" % (width, url)).encode("utf-8", "surrogatepass")).hexdigest() + ".jpg"
        folder = os.path.join(self.data_dir, "cache", "plex-images")
        cached = os.path.join(folder, name)
        try:
            with open(cached, "rb") as handle:
                return handle.read(), "image/jpeg"
        except OSError:
            pass
        body, content_type = self.fetch_image(url)
        if len(body) <= SMALL_ENOUGH:
            return body, content_type
        with self._shrinking:   # a few at a time: a grid asks for hundreds at once
            try:
                done = subprocess.run(
                    [shutil.which("ffmpeg") or "ffmpeg", "-v", "error", "-i", "pipe:0", "-frames:v", "1",
                     "-vf", "scale='min(iw,%d)':-2" % width, "-q:v", "4", "-f", "mjpeg", "pipe:1"],
                    input=body, capture_output=True, timeout=20)
            except (OSError, subprocess.SubprocessError):
                return body, content_type
        small = done.stdout
        if done.returncode != 0 or not small.startswith(b"\xff\xd8"):
            return body, content_type   # not a picture ffmpeg reads: as it came
        try:
            os.makedirs(folder, exist_ok=True)
            tmp = cached + ".tmp"
            with open(tmp, "wb") as handle:
                handle.write(small)
            os.replace(tmp, cached)
            self._prune_images(folder)
        except OSError:
            pass
        return small, "image/jpeg"

    def _prune_images(self, folder):
        """Keep the picture folder under IMAGE_CACHE_FILES: the oldest go first. Checked every 500 new files."""
        self._images_made += 1
        if self._images_made % 500:
            return
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.stat().st_mtime)
        except OSError:
            return
        for entry in entries[:max(0, len(entries) - IMAGE_CACHE_FILES)]:
            try:
                os.remove(entry.path)
            except OSError:
                pass

    def own_conversion(self, sid, token):
        with self._owners_lock:
            self._owners[sid] = authmod.token_hash(token)
            self._owners.move_to_end(sid)
            while len(self._owners) > CONVERSION_OWNERS:
                self._owners.popitem(last=False)

    def conversion_owner(self, sid):
        with self._owners_lock:
            return self._owners.get(sid)

    def fetch_image(self, url):
        """(bytes, content type) of an artwork address from the catalog, IMAGE_FETCHES at a time. Raises Refused."""
        if not self._fetching.acquire(timeout=IMAGE_WAIT):
            raise Refused(503, "artwork busy")
        try:
            return self._fetch_image(url)
        finally:
            self._fetching.release()

    def _fetch_image(self, url):
        try:
            resp = None
            for _hop in range(4):   # redirects are followed by hand: none may lead to this network
                if _local_host(url):
                    raise Refused(404, "artwork unavailable")
                if resp is not None:
                    resp.close()
                resp = self.artwork_http.get(url, headers={"User-Agent": USER_AGENT}, timeout=(5, 20), stream=True,
                                             allow_redirects=False)
                if resp.status_code not in (301, 302, 303, 307, 308) or not resp.headers.get("Location"):
                    break
                url = urllib.parse.urljoin(url, resp.headers["Location"])
        except requests.RequestException:
            if resp is not None:
                resp.close()
            raise Refused(502, "artwork unavailable")
        try:
            if resp.status_code != 200:
                raise Refused(404 if resp.status_code in (403, 404, 410) else 502, "artwork unavailable")
            body = resp.raw.read(IMAGE_LIMIT + 1, decode_content=True)
            if len(body) > IMAGE_LIMIT:
                raise Refused(502, "artwork too large")
            kind = resp.headers.get("Content-Type") or ""
            return body, kind if kind.lower().startswith("image/") else "image/jpeg"
        finally:
            resp.close()

    # -- lifecycle
    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._supervise, name="plex", daemon=True)
            self._thread.start()
            self.metadata.start()
        return self

    def stop(self):
        self._stopping.set()
        self._wake.set()
        self.metadata.stop()
        self.transcoder.stop_all()
        for flush in (getattr(self.facts, "flush", None), getattr(self.views, "flush", None)):
            if flush is not None:   # whatever the minute-save throttles held back (RevEngine review)
                try:
                    flush()
                except Exception:  # noqa: BLE001 - a flush must never block the shutdown
                    log.exception("Plex: flushing state at shutdown failed")
        self._close()

    def _details_token(self):
        """The sidecar's own token for Plex's metadata service, while Plex is switched on (else the worker rests)."""
        return self.identity().online_token if self.settings().get("enabled") and self.connected() else ""

    def connected(self, identity=None):
        """Claimed, and not disconnected with the Disconnect button since."""
        identity = identity or self.identity()
        return identity.claimed and not connectmod.is_disconnected(self.data_dir, identity.machine_id)

    def _connected(self):
        """After Connect: the sidecar may be newly claimed. Look again for its certificate and libraries now."""
        self.auth.forget()
        self._sections = (None, 0.0)
        self._sidecar = (None, 0.0)
        self._advertised = ("", True)
        self._wake.set()

    def _disconnected(self):
        """After Disconnect: stop serving at once (reconcile keeps it stopped until the next Connect)."""
        self.auth.forget()
        self._sections = (None, 0.0)
        with self._lock:
            self.reason = DISCONNECTED
            self._close_locked()
        self._wake.set()

    def on_config(self, _old, _new):
        """Config listener: a switch, port or sidecar change takes effect at once; the library is rebuilt."""
        self.auth.forget()
        self._refresh.set()
        self._wake.set()

    def refresh_library(self):
        self._refresh.set()
        self._wake.set()

    def _supervise(self):
        while not self._stopping.is_set():
            if self._refresh.is_set():
                self._refresh.clear()
                if self.library is not None:
                    try:
                        self.library.refresh()
                    except Exception:  # noqa: BLE001 - the old indexes keep serving
                        log.exception("Plex: could not rebuild the library")
            try:
                self.reconcile()
            except Exception:  # noqa: BLE001
                log.exception("Plex: could not start or stop the listener")
            self.advertise()
            self._wake.wait(RETRY_EVERY)
            self._wake.clear()

    def reconcile(self):
        """Start, stop or move the listener to match the config and the sidecar."""
        plex = self.settings()
        port = _int(plex.get("port"), DEFAULT_PORT) or DEFAULT_PORT
        with self._lock:
            if not plex.get("enabled") and plex.get("live_enabled") is not True:
                # Live TV runs on live_enabled alone (config validation requires the identity
                # URL for either switch): with VOD off but live on, the listener still runs
                # and serves the merged Live TV providers; both off is the only closed state.
                self.reason = "switched off in Settings"
                self._close_locked()   # _vod_was_on stays: a pre-timeline conversion can survive this close, and the next live-only entry must still stop it
                return
            machine = self.certs.identity.machine_id
            if connectmod.is_disconnected(self.data_dir, machine):
                self.reason = DISCONNECTED
                self._close_locked()
                return
            if not plex.get("enabled"):
                # Live-only: the listener stays up for Live TV, but VOD playback does not —
                # stop local conversions on the transition (they would hold provider
                # lines and their pings could otherwise keep them alive indefinitely).
                # Once per transition, not per reconcile round.
                if self._vod_was_on:
                    self._stop_local_viewers()
                self._vod_was_on = False
            else:
                self._vod_was_on = True
            if self._httpd is not None and self._port != port:
                self._close_locked()
            if self._httpd is not None:
                self.reason = ""
                return
            if self.certs.context(force=True) is None:
                self.reason = self.certs.error
                return
            try:
                httpd = PlexHTTPSServer((self.host, port), self)
            except OSError as exc:
                self.reason = "cannot listen on port %d: %s" % (port, exc)
                log.error("Plex: %s", self.reason)
                return
            try:
                threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.5}, name="plex-https",
                                 daemon=True).start()
            except RuntimeError as exc:
                # Thread never started: do not record the listener as running (the next
                # reconcile must retry, not early-return on a bound-but-dead socket).
                httpd.server_close()
                self.reason = "cannot start the Plex listener thread: %s" % exc
                log.error("Plex: %s", self.reason)
                return
            self._httpd, self._port, self.reason = httpd, port, ""
            log.info("Plex: serving %s on port %d", self.certs.identity.friendly_name, port)

    def _close(self):
        with self._lock:
            self._close_locked()

    def _close_locked(self):
        httpd, self._httpd, self._port = self._httpd, None, None
        if httpd is not None:
            httpd.shutdown()
            httpd.server_close()
            log.info("Plex: stopped listening")
            # Closing the listener leaves accepted connections open: the apps already playing stop now as well, and
            # their conversions and provider lines go with them.
            viewers, self._viewers = self._viewers, set()
            self._stop_local_viewers(viewers)

    def _stop_local_viewers(self, viewers=None):
        """Stop local conversions/plays. viewers=None (the live-only switch): stop every
        conversion outright — including pre-timeline sessions never added to _viewers —
        but NOT plays by client IP: Plays.stop_viewer(ip) would end non-Plex plays from
        the same household address too; Plex part plays wind down via the VOD-off part
        refusals and their own idle timers. An explicit viewers set (listener close):
        stop those viewers outright, plays included, over a snapshot (the set is live)."""
        if viewers is None:
            try:
                self.transcoder.stop_all()
            except Exception:  # noqa: BLE001
                log.exception("Plex: stopping all conversions at shutdown/live-only switch failed")
            return
        for viewer in list(viewers):
            try:
                self.transcoder.stop_viewer(viewer)
            except Exception:  # noqa: BLE001 - stopping playback must never break reconcile/close
                log.exception("Plex: stopping a conversion at shutdown/live-only switch failed")
            if self.plays is not None and hasattr(self.plays, "stop_viewer"):
                try:
                    self.plays.stop_viewer(viewer)
                except Exception:  # noqa: BLE001
                    log.exception("Plex: stopping a VOD play at shutdown/live-only switch failed")

    def advertise(self):
        """Keep the sidecar's customConnections on http://<Base URL host>:<plex.port> while Plex is on and connected:
        set after Connect, at startup and whenever Base URL or the port changes; a failure is retried each round."""
        # Live-only mode advertises too: apps must be told the facade's address to reach
        # its Live TV providers (the library snapshot stays empty while VOD is off).
        if not (self.settings().get("enabled") or self.settings().get("live_enabled") is True) \
                or not self.identity_url() or not self.connected():
            return
        url = connectmod.advertised(self.get_config())["url"]
        last, ok = self._advertised
        if not url or (url == last and ok):
            return
        try:
            self.connector.advertise(url)
            self._advertised = (url, True)
        except connectmod.ConnectError as exc:
            if url != last or ok:
                log.warning("Plex: could not set the address the Plex apps use (%s): %s", url, exc)
            self._advertised = (url, False)

    @property
    def port(self):
        return self._port

    # -- status
    def _section_check(self, identity):
        """The sidecar's own section list, with its online token: are the two control libraries there?"""
        value, asked = self._sections
        if value is not None and time.monotonic() - asked < 60:
            return value
        value = {"sections_ok": False, "control_sections": []}
        base = self.identity_url()
        if base and identity.online_token:
            try:
                resp = self.http.get(base + "/library/sections", timeout=3, allow_redirects=False,
                                     headers={"Accept": "application/xml", "X-Plex-Token": identity.online_token})
                if resp.status_code == 200:
                    dirs = list(ET.fromstring(resp.content).iter("Directory"))
                    value["control_sections"] = sorted(({"id": d.get("key") or "", "title": d.get("title") or ""}
                                                        for d in dirs), key=lambda d: d["id"])
                    grant = authmod.grant_of(dirs)
                    value["sections_ok"] = grant.movies and grant.tv
                else:
                    value["sections_error"] = "the sidecar answered %d" % resp.status_code
            except (requests.RequestException, ET.ParseError) as exc:
                value["sections_error"] = "the sidecar did not answer (%s)" % exc.__class__.__name__
        self._sections = (value, time.monotonic())
        return value

    def _sidecar_check(self, identity):
        """Is the coax-plex container there? True when the identity server URL answers at all, False when it does
        not, or when there is no URL and no identity in the folder either; None when only the folder is known."""
        value, asked = self._sidecar
        if asked and time.monotonic() - asked < 30:
            return value
        base = self.identity_url()
        value = None if identity.machine_id else False
        if base:
            try:
                self.http.get(base + "/identity", timeout=3, allow_redirects=False).close()
                value = True
            except requests.RequestException:
                value = False
        self._sidecar = (value, time.monotonic())
        return value

    def status(self):
        """For /api/plex/status (the Settings page). `connected`: the sidecar is claimed (Connect worked);
        `sections`: coax's own libraries with their title counts; `metadata`: how far Plex's details have come
        ({total, done, matched, running})."""
        plex = self.settings()
        identity = self.identity()
        out = {"enabled": bool(plex.get("enabled")), "running": self._httpd is not None, "port": self._port,
               "reason": self.reason or (self.certs.error if self.certs.expired() else ""),
               "identity_url_set": bool(self.identity_url()),
               "identity_ok": bool(identity.machine_id), "identity_error": identity.error,
               "claimed": identity.claimed, "connected": self.connected(identity),
               "machine_identifier": identity.machine_id,
               "friendly_name": identity.friendly_name, "library": self.library is not None, "sections": [],
               "metadata": self.metadata.status()}
        lister = getattr(self.library, "section_list", None)
        if callable(lister):
            try:
                out["sections"] = lister()
            except Exception:  # noqa: BLE001 - the rest of the status still answers
                log.exception("Plex: could not list the libraries")
        address = connectmod.advertised(self.get_config())
        last, ok = self._advertised
        shown = address["url"].split("//", 1)[-1]
        out.update(advertised=shown, address_warning=address["warning"],
                   address_set=bool(shown) and last == address["url"] and ok)
        out.update(self.certs.status())
        out.update(self._section_check(identity))
        out["sidecar_reachable"] = self._sidecar_check(identity)
        if out["sidecar_reachable"] is False:
            out["sidecar_hint"] = SIDECAR_HINT
        return out


def start(get_config, data_dir, plays=None, library=None):
    return PlexService(get_config, data_dir, plays=plays, library=library).start()
