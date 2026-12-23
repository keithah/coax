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

import requests
import urllib3

from app.guide import output
from app.providers import net

DEADLINE = 20
MAX_PLAYLIST = 2 << 20
MAX_SEGMENT = 64 << 20
HOPS = 5
UNKNOWN = 45.0   # how far to hold a track back while the engine has not said: it joins about 60 s from the source's newest
LEAST = 3   # segments a track's playlist keeps, however far it is held back: a player starts that many from the end
KEEP = 900   # a name unused this long is forgotten: far longer than a live playlist lists a segment
NAME = r"[0-9a-f]{32}\.[a-z0-9]{2,6}"
# By the name's ending, never the source's own type: a page it sent would run as one of coax's. Players also go by the
# ending (ffmpeg refuses a segment whose ending does not fit), so it is kept when it is one of these.
TYPES = {"m3u8": "application/vnd.apple.mpegurl", "ts": "video/mp2t", "aac": "audio/aac", "ac3": "audio/ac3",
         "ec3": "audio/eac3", "mp3": "audio/mpeg", "mp4": "video/mp4", "m4s": "video/mp4", "m4a": "audio/mp4",
         "m4v": "video/mp4", "cmfa": "audio/mp4", "cmfv": "video/mp4", "cmft": "application/mp4", "mov": "video/quicktime",
         "mpegts": "video/mp2t", "mpg": "video/mpeg", "mpeg": "video/mpeg", "mp2": "audio/mpeg", "eac3": "audio/eac3",
         "wav": "audio/wav", "flac": "audio/flac", "ogg": "audio/ogg", "vtt": "text/vtt", "webvtt": "text/vtt",
         "bin": "application/octet-stream"}
# The tags passed on. Any other can name an address (a preload hint, a date range), and none is needed to play.
# Not EXT-X-PROGRAM-DATE-TIME: the served video has no dates, and Kodi, timing the one by dates and the other from 0, waited
# at the first break for good (Pluto, Dec 23, 2026).
TAGS = {"EXTM3U", "EXT-X-VERSION", "EXT-X-TARGETDURATION", "EXT-X-MEDIA-SEQUENCE", "EXT-X-DISCONTINUITY-SEQUENCE",
        "EXT-X-DISCONTINUITY", "EXT-X-ENDLIST", "EXT-X-PLAYLIST-TYPE", "EXT-X-INDEPENDENT-SEGMENTS", "EXT-X-START",
        "EXT-X-BYTERANGE", "EXT-X-GAP", "EXT-X-KEY", "EXT-X-MAP"}
# The same for the attributes of the tags that have a URI.
ATTRIBUTES = {"TYPE", "URI", "GROUP-ID", "LANGUAGE", "ASSOC-LANGUAGE", "NAME", "DEFAULT", "AUTOSELECT", "FORCED",
              "INSTREAM-ID", "BIT-DEPTH", "SAMPLE-RATE", "CHARACTERISTICS", "CHANNELS",
              "METHOD", "IV", "KEYFORMAT", "KEYFORMATVERSIONS", "BYTERANGE"}
BREAK = "#EXT-X-DISCONTINUITY"
LASTING = ("#EXT-X-KEY", "#EXT-X-MAP")   # hold for every segment after them
WHOLE = ("#EXT-X-VERSION", "#EXT-X-TARGETDURATION", "#EXT-X-MEDIA-SEQUENCE", "#EXT-X-PLAYLIST-TYPE",
         "#EXT-X-INDEPENDENT-SEGMENTS", "#EXT-X-START")   # of the playlist, not of a segment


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
        self._urls = {}   # (channel uuid, name) -> [address, origin, last used, newest segment number given, added to its break numbers]
        self._swept = 0.0

    def name(self, uuid, url, origin, ending=None):
        """origin: (the provider's id, the channel's own stream address) the address came from. It is read as that
        provider's however the channel's streams are reordered since: its route, and what it may name, are its own."""
        if ending is None:
            ending = urlsplit(url).path.rpartition(".")[2].lower()
            ending = ending if ending in TYPES else "bin"
        digest = hmac.new(self._key, ("%s|%s|%s" % (uuid, origin[0], url)).encode("utf-8", "surrogatepass"), hashlib.sha256)
        name, now = "%s.%s" % (digest.hexdigest()[:32], ending), time.monotonic()
        with self._lock:
            if now - self._swept > 60:
                self._urls = {k: v for k, v in self._urls.items() if now - v[2] < KEEP}
                self._swept = now
            self._urls[(uuid, name)] = [url, origin, now, *(self._urls.get((uuid, name)) or [None] * 5)[3:]]
        return name

    def url(self, uuid, name):
        """(the address a name of this channel stands for, its origin), or None."""
        with self._lock:
            found = self._urls.get((uuid, name))
            if found is None:
                return None
            found[2] = time.monotonic()
            return found[0], found[1]

    def tracks(self, uuid, lines, origin, query="", shift=0):
        """The master playlist's EXT-X-MEDIA lines (absolute addresses) with coax's addresses in them. shift: what the
        served video's break numbers are ahead of the source's."""
        def own(url):
            name = self.name(uuid, url, origin, "m3u8")
            with self._lock:
                self._urls[(uuid, name)][4] = shift
            return "/stream/%s/media/%s%s" % (uuid, name, query)
        return [_with_uri(line, own) for line in lines]

    def _hold_back(self, uuid, name, first, seconds, behind, least=LEAST):
        """How many of a track's segments to list. The video is served behind the source by its reserve, so the track
        is too, by whole segments: with both at their newest a player would start the sound that much too early.
        A playlist never takes a segment back, unless the source started its numbers over (first None: it has none, so
        two playlists cannot be compared). behind None: not known yet."""
        behind = UNKNOWN if behind is None else behind
        count, held = len(seconds), 0.0
        while count > least and held + seconds[count - 1] / 2 <= behind:
            count -= 1
            held += seconds[count]
        with self._lock:
            found = self._urls.get((uuid, name))
            if found is not None and first is not None:
                given = found[3]
                if given is not None and first + count - 1 < given < first + len(seconds):
                    count = given - first + 1
                found[3] = first + count - 1
        return count

    def playlist(self, uuid, name, text, url, origin, query="", behind=0.0, start=None, end=None):
        """The track's playlist, read from url, with coax's addresses in it: relative ones, beside its own. behind: how
        far the served video is behind the source, in seconds. start: the break number the video's playlist starts at,
        and so this one: the source lists fewer segments than coax serves, and Kodi 21 crashes when one of the two
        still lists a break the other has dropped. end: the break number of the video's newest segment: a player that finds
        the next section here first looks for its video, has none, and never asks again."""
        if not text.lstrip("\ufeff").startswith("#EXTM3U"):
            raise RenditionError("the source sent no playlist")

        def own(address):
            try:
                address = urljoin(url, address)
                if not address.lower().startswith(("http://", "https://")):
                    raise RenditionError("the track needs a key coax cannot pass on")
                return self.name(uuid, address, origin) + query
            except ValueError:   # its text can hold the address
                raise RenditionError("the source names a broken address") from None

        with self._lock:
            shift = (self._urls.get((uuid, name)) or [None] * 5)[4] or 0
        out, ends, seconds, first, breaks, count = ["#EXTM3U"], [], [], None, [], 0
        try:
            for line in text.lstrip("\ufeff").splitlines():
                line = line.strip()
                if line.startswith("#EXTINF:"):
                    out.append(line.partition(",")[0] + ",")   # without its title
                    seconds.append(float(out[-1][8:-1]))
                elif line.startswith("#EXT-X-DISCONTINUITY-SEQUENCE:"):
                    shift += int(line[30:])
                elif line == "#EXTM3U":
                    continue
                elif line.startswith("#"):
                    if line[1:].partition(":")[0] in TAGS:
                        out.append(_with_uri(line, own))
                        count += line == BREAK
                    if line.startswith("#EXT-X-MEDIA-SEQUENCE:"):
                        first = int(line[22:])
                elif line:
                    out.append(own(line))
                    ends.append(len(out))
                    breaks.append(count)
        except ValueError:
            raise RenditionError("the source sent a broken playlist") from None
        if len(seconds) != len(ends):
            raise RenditionError("the source sent a broken playlist")
        bare = not any(line.startswith("#EXT-X-KEY") and "METHOD=NONE" not in line for line in out)
        skip = 0    # segments from before the video's first: not listed
        if start is not None and first is not None:
            skip = next((k for k, n in enumerate(breaks) if shift + n >= start), 0)
        count = self._hold_back(uuid, name, first, seconds, behind, LEAST + skip)
        while end is not None and first is not None and count > skip + 1 and shift + breaks[count - 1] > end:
            count -= 1
        out = out if count == len(ends) else out[:ends[count - 1]]
        lead = shift + breaks[skip] - start if start is not None and ends else -1
        if 0 <= lead <= 100:    # breaks the video still lists come first, without their segments
            cut, end = ends[skip - 1] if skip else 1, ends[skip]
            tags = [line for line in out[1:cut] if line.startswith(LASTING + WHOLE)] + [line for line in out[cut:end] if line != BREAK]
            whole = ["#EXT-X-MEDIA-SEQUENCE:%d" % (first + skip) if skip and line.startswith("#EXT-X-MEDIA-SEQUENCE:") else line
                     for line in tags if line.startswith(WHOLE)]
            lasting = [line for line in tags if line.startswith(LASTING)]   # first: Kodi copies "encrypted" from part to part
            out = out[:1] + whole + lasting + [BREAK] * lead + [line for line in tags if not line.startswith(LASTING + WHOLE)] + out[end:]
            shift = start
        if shift > 0 or BREAK in out:   # a 0 too: without it Kodi puts the first segments in the part it is playing
            out[0] += "\n#EXT-X-DISCONTINUITY-SEQUENCE:%d" % max(shift, 0)
        if bare:    # no segment has a key, which needs no line: Kodi takes one in the subtitles for the audio's too
            out = [line for line in out if not line.startswith("#EXT-X-KEY")]
        return "\n".join(out) + "\n"


def _with_uri(line, address):
    """The tag with address(its URI) as its URI and only the attributes in ATTRIBUTES. As it is when it has none."""
    tag, _colon, attrs = line.partition(":")
    if tag not in ("#EXT-X-MEDIA", "#EXT-X-KEY", "#EXT-X-MAP"):
        return line
    out = []
    for key, (value, start, _end) in output._hls_attr_spans(attrs).items():
        if key in ATTRIBUTES:
            quoted = key == "URI" or start > 0 and attrs[start - 1] == '"'
            out.append('%s="%s"' % (key, address(value) if key == "URI" else value) if quoted else "%s=%s" % (key, value))
    return tag + ":" + ",".join(out)


def _addresses(host, resolve):
    """Whether each address of host is one at home: [] without one, or for a name when resolve is False."""
    host = (host or "").rstrip(".").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return [True]
    try:
        found = [ipaddress.ip_address(host.partition("%")[0])]
    except ValueError:
        try:
            found = [ipaddress.ip_address(socket.inet_aton(host))]   # the old forms: 127.1, 2130706433, 0x7f.1
        except (OSError, UnicodeError):
            try:
                found = [ipaddress.ip_address(info[4][0].partition("%")[0])
                         for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)] if resolve else []
            except (OSError, UnicodeError):
                found = []
    return [not _inner(ip).is_global for ip in found]


def _inner(ip):
    """The IPv4 address an IPv6 one stands for (mapped, 6to4, NAT64, the old ::1.2.3.4), else the address."""
    if ip.version == 4:
        return ip
    if int(ip) >> 32 in (0, 0x64ff9b << 64):
        return ipaddress.ip_address(int(ip) & 0xffffffff)
    return ip.ipv4_mapped or ip.sixtofour or ip


def _checked(url, at_home, resolve):
    """The address as requests will ask for it, once it may be read. Parsers differ on odd ones ("a\\@b", "%31"): only the
    one that is asked for counts, and only when both read the same host in it."""
    url = requests.Request("GET", url).prepare().url
    host = (urlsplit(url).hostname or "").strip("[]")
    asked = (urllib3.util.parse_url(url).host or "").strip("[]").lower()
    if urlsplit(url).scheme not in ("http", "https") or not host or host != asked or "%" in host \
            or not at_home and not _on_internet(host, resolve):
        raise RenditionError("the source names an address coax does not read")
    return url


def _on_internet(host, resolve):
    """One address at home is enough to refuse it, and so is a name without any."""
    found = _addresses(host, resolve)
    return not any(found) if found else not resolve


def read(provider, url, source, limit, byte_range=None):
    """(status, body, the address that answered, its Content-Range) of one of the source's addresses.

    source: the channel's own stream address. A provider on the internet must not have coax read addresses at home for
    it, where coax itself is open without a sign-in; one at home (FastChannels' bridge) may name others there. Checked
    at each redirect. shortcut: a name can answer another address when it is asked again, and over a proxy it is not
    looked up at all; pin the checked address if a provider is ever that hostile."""
    provider = provider or {}
    # Over a proxy the names are the proxy's to look up: asking here would show them outside the VPN.
    resolve = not net.proxies_for(provider.get("id"), kind=provider.get("type"))
    trusted = _addresses(urlsplit(source).hostname, resolve)
    at_home = bool(trusted) and all(trusted)   # one address on the internet is enough not to trust it
    end = time.monotonic() + DEADLINE
    headers = {"Accept-Encoding": "identity"}
    if byte_range:
        headers["Range"] = byte_range
    for _hop in range(HOPS):
        resp = None
        try:
            url = _checked(url, at_home, resolve)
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
