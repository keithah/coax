"""The separate audio and subtitle tracks of a direct HLS channel, read through coax (/stream/<uuid>/media/<name>).

The source's own addresses can hold the provider's login, and can be reachable only from coax's network. So a signed-in
device gets coax's: a name per address, that says nothing of what it stands for. The tracks are read when the player
asks, over the provider's route, one answer at a time. Nothing is stored but the names.
"""

import base64
import hashlib
import hmac
import ipaddress
import re
import socket
import threading
import time
from urllib.parse import urljoin, urlsplit

from app.guide import output
from app.providers import net

DEADLINE = 20
MAX_PLAYLIST = 2 << 20
MAX_SEGMENT = 64 << 20
HOPS = 5
KEEP = 900   # a name unused this long is forgotten: far longer than a live playlist lists a segment
NAME = r"[0-9a-f]{32}\.[a-z0-9]{2,6}"
# By the name's ending, never the source's own type: a page it sent would run as one of coax's. Players also go by the
# ending (ffmpeg refuses a segment whose ending does not fit), so it is kept when it is one of these.
TYPES = {"m3u8": "application/vnd.apple.mpegurl", "ts": "video/mp2t", "aac": "audio/aac", "ac3": "audio/ac3",
         "ec3": "audio/eac3", "mp3": "audio/mpeg", "mp4": "video/mp4", "m4s": "video/mp4", "m4a": "audio/mp4",
         "m4v": "video/mp4", "cmfa": "audio/mp4", "cmfv": "video/mp4", "cmft": "application/mp4", "vtt": "text/vtt",
         "webvtt": "text/vtt", "bin": "application/octet-stream"}
# The tags passed on. Any other can name an address (a preload hint, a date range), and none is needed to play.
TAGS = {"EXTM3U", "EXT-X-VERSION", "EXT-X-TARGETDURATION", "EXT-X-MEDIA-SEQUENCE", "EXT-X-DISCONTINUITY-SEQUENCE",
        "EXT-X-DISCONTINUITY", "EXT-X-ENDLIST", "EXT-X-PLAYLIST-TYPE", "EXT-X-INDEPENDENT-SEGMENTS", "EXT-X-START",
        "EXT-X-BYTERANGE", "EXT-X-PROGRAM-DATE-TIME", "EXT-X-GAP", "EXT-X-KEY", "EXT-X-MAP"}


class RenditionError(Exception):
    """Why a track could not be read. Never its address."""

    def __init__(self, message, status=502):
        super().__init__(message)
        self.status = status


class Names:
    """The names coax gives the source's addresses, in memory. The same address always has the same name, also after a
    restart: to a player a segment whose address changes is a new one."""

    def __init__(self, key):
        self._key = base64.b64decode(key)   # keyed: a plain hash would let a guess at the login be checked
        self._lock = threading.Lock()
        self._urls = {}   # (channel uuid, name) -> [address, last used]
        self._swept = 0.0

    def name(self, uuid, url, ending=None):
        if ending is None:
            ending = urlsplit(url).path.rpartition(".")[2].lower()
            ending = ending if ending in TYPES else "bin"
        digest = hmac.new(self._key, ("%s|%s" % (uuid, url)).encode("utf-8", "surrogatepass"), hashlib.sha256)
        name, now = "%s.%s" % (digest.hexdigest()[:32], ending), time.monotonic()
        with self._lock:
            if now - self._swept > 60:
                self._urls = {k: v for k, v in self._urls.items() if now - v[1] < KEEP}
                self._swept = now
            self._urls[(uuid, name)] = [url, now]
        return name

    def url(self, uuid, name):
        """The address a name of this channel stands for, or None."""
        with self._lock:
            found = self._urls.get((uuid, name))
            if found is None:
                return None
            found[1] = time.monotonic()
            return found[0]

    def tracks(self, uuid, lines, query=""):
        """The master playlist's EXT-X-MEDIA lines (absolute addresses) with coax's addresses in them."""
        return [_with_uri(line, lambda url: "/stream/%s/media/%s%s" % (uuid, self.name(uuid, url, "m3u8"), query))
                for line in lines]

    def playlist(self, uuid, text, url, query=""):
        """A track's playlist, read from url, with coax's addresses in it: relative ones, beside its own."""
        if not text.lstrip("\ufeff").startswith("#EXTM3U"):
            raise RenditionError("the source sent no playlist")

        def own(address):
            try:
                address = urljoin(url, address)
                if not address.lower().startswith(("http://", "https://")):
                    raise RenditionError("the track needs a key coax cannot pass on")
                return self.name(uuid, address) + query
            except ValueError:   # its text can hold the address
                raise RenditionError("the source names a broken address") from None

        out = []
        for line in text.lstrip("\ufeff").splitlines():
            line = line.strip()
            if line.startswith("#EXTINF:"):
                out.append(line.partition(",")[0] + ",")   # without its title
            elif line.startswith("#"):
                if line[1:].partition(":")[0] in TAGS:
                    out.append(_with_uri(line, own))
            elif line:
                out.append(own(line))
        return "\n".join(out) + "\n"


def _with_uri(line, address):
    """The tag with address(its URI) as its URI, quoted. As it is without one."""
    tag, colon, attrs = line.partition(":")
    uri = output._hls_attr_spans(attrs).get("URI") if tag in ("#EXT-X-MEDIA", "#EXT-X-KEY", "#EXT-X-MAP") else None
    if not uri:
        return line
    value, start, end = uri
    quoted = start > 0 and attrs[start - 1] == '"'
    new = address(value)
    return tag + colon + attrs[:start] + (new if quoted else '"%s"' % new) + attrs[end:]


def _at_home(host, resolve):
    """Whether host is an address that is not on the internet. resolve False: judged by its text, not asked of DNS."""
    host = (host or "").rstrip(".").lower()
    try:
        found = [ipaddress.ip_address(host.partition("%")[0])]
    except ValueError:
        if host == "localhost" or host.endswith(".localhost"):
            return True
        try:
            found = [ipaddress.ip_address(info[4][0].partition("%")[0])
                     for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)] if resolve else []
        except (OSError, UnicodeError):   # no such name: the request says so
            found = []
    return any(not (getattr(ip, "ipv4_mapped", None) or ip).is_global for ip in found)


def read(provider, url, source, limit, byte_range=None):
    """(status, body, the address that answered, its Content-Range) of one of the source's addresses.

    source: the channel's own stream address. A provider on the internet must not have coax read addresses at home for
    it, where coax itself is open without a sign-in; one at home (FastChannels' bridge) may name others there. Checked
    at each redirect. shortcut: a name can answer another address when it is asked again, pin the checked one if a
    provider is ever hostile."""
    provider = provider or {}
    # Over a proxy the names are the proxy's to look up: asking here would show them outside the VPN.
    resolve = not net.proxies_for(provider.get("id"), kind=provider.get("type"))
    at_home = _at_home(urlsplit(source).hostname, resolve)
    end = time.monotonic() + DEADLINE
    headers = {"Accept-Encoding": "identity"}
    if byte_range:
        headers["Range"] = byte_range
    for _hop in range(HOPS):
        resp = None
        try:
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not at_home and _at_home(parts.hostname, resolve):
                raise RenditionError("the source names an address coax does not read")
            resp = net.send("GET", url, provider, label="track", deadline=end, headers=headers, follow=False, stream=True)
            if resp.is_redirect:
                url = urljoin(url, resp.headers["Location"])
                continue
            if resp.status_code not in (200, 206):
                raise RenditionError("the source answered HTTP %d" % resp.status_code,
                                     404 if resp.status_code in (404, 410) else 502)
            return resp.status_code, net.read_body(resp, end, "track", limit), url, resp.headers.get("Content-Range")
        except RenditionError:
            raise
        except Exception as exc:  # noqa: BLE001 - its text can hold the address, and urllib3 raises its own from a read
            raise RenditionError("the source did not answer (%s)" % type(exc).__name__) from None
        finally:
            if resp is not None:
                resp.close()
    raise RenditionError("the source redirects too often")
