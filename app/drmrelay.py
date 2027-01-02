"""The DRM relay (/client/v1/drm): a FastChannels channel's manifest address, certificate and keys, so an app plays the
source's own encrypted stream without reaching FastChannels, at home or away.

The provider and fastchannels.resolve supply the starting addresses. For DASH templates a player supplies a path
and query under a named directory. The direct stream goes from the source to the player without an engine or line slot.

A source can tell the player to start a live stream in the past (EXT-X-START, Sling). AVPlayer obeys, so coax hands out
such a stream's playlists itself (/fairplay/live/), without that tag; the video still goes from the source to the player.

With a WARP endpoint a stream, HLS or DASH, has a second entry (/<system>/warp/): the same encrypted stream, its
playlists or manifest and its segments read by coax through the WARP endpoint, for a source that refuses the place the
player is in.
"""
import base64
import io
import logging
import re
import threading
import time
import xml.etree.ElementTree as ET
from urllib.parse import unquote, urljoin, urlsplit
from xml.sax.saxutils import escape, quoteattr

import requests

from app import pvr, renditions, rewind
from app.guide import output
from app.recordings.dash import history as dash_history, local_name as _local, timestamp

log = logging.getLogger("coax.server")

DEADLINE = 20
PROBE_DEADLINE = 3   # for each playlist read before a play starts: an app gives up on a start after 30 s
MAX_KEY_REQUEST = 128 << 10
MAX_ANSWER = 1 << 20
MAX_MANIFEST = 4 << 20   # an MPD with an ad period per break
CERTIFICATE_FOR = 3600
FRAMING = ("host", "content-length", "transfer-encoding", "connection")   # the request's own, never a stored one
SOURCE_FOR = 24 * 3600   # how long after its last question a play still has the stream it started with
PLAY_FOR = 120   # a play has no end coax can see: it leaves Status this long after its last manifest or license
# ... and counts toward its source's stream limit this long, unless its device plays something else before: players ask
# for their key once, at the start. Longer than a game, so a play still on is not forgotten.
HELD_FOR = 4 * 3600


# The playlist tags passed on by warp_playlist. Any other can name an address (a date range, a preload hint, a steering
# server) that the player would then ask itself, and none is needed to play.
# Not EXT-X-START: these are live channels, and one plays from live.
TAGS = (renditions.TAGS - {"EXT-X-START"}) | {"EXTINF", "EXT-X-STREAM-INF", "EXT-X-MEDIA", "EXT-X-I-FRAME-STREAM-INF", "EXT-X-I-FRAMES-ONLY",
                          "EXT-X-SESSION-KEY", "EXT-X-PROGRAM-DATE-TIME"}
LISTS = ("EXT-X-STREAM-INF", "EXT-X-MEDIA", "EXT-X-I-FRAME-STREAM-INF")   # what they name is a playlist
# The same for a DASH manifest (warp_mpd). A SegmentTemplate's addresses, which can hold $Number$ and the like:
ADDRESSED = ("media", "initialization", "index", "bitstreamSwitching")
# ... and what names an address the player would ask itself, and is not needed to play. Without its patches a player
# reads the whole manifest again.
DROPPED = ("PatchLocation", "ContentSteering", "Metrics")


class RelayError(Exception):
    """What went wrong, naming the step. Never the upstream's answer or address. status is FastChannels' HTTP status when
    it is what went wrong, else 0."""

    def __init__(self, text, status=0):
        super().__init__(text)
        self.status = status


def at_fastchannels(provider, address):
    """A stored address made absolute, or "" when it is not on the provider's own server."""
    from app.providers import fastchannels
    root = fastchannels.base(provider)
    try:
        address = fastchannels._abs_url(root, address)
        same = fastchannels.http_origin(urlsplit(address)) == fastchannels.http_origin(urlsplit(root))
    except ValueError:
        return ""
    return address if same else ""


def public(url):
    """Whether an address a source gave is one on the public internet."""
    from app.netguard import _local_host
    return url.isascii() and url.lower().startswith(("http://", "https://")) and not _local_host(url)


def with_key_uri(found, uri):
    """Add the player's key URI only to this request to the same-origin FairPlay license service."""
    if (uri and len(uri) <= 4096 and re.fullmatch(r"skd://[!-~]+", uri)
            and "/fairplay/" in urlsplit(found["license"]).path):
        return {**found, "headers": {**found["headers"], "X-FC-Key-URI": uri}}
    return found


def addresses(provider, entry, system):
    """{"manifest", "license", and for FairPlay "certificate" (an address or "") and "inline" (base64 or "")}: what the
    relay asks for one channel and key system, or None when the stored fields do not name them. "headers" are those
    FastChannels names for a license request: they go there with it, and nowhere else.

    A source with both systems has its Widevine stream, license included, under "widevine". Without that the one stored
    address counts only as FairPlay's, and only when its path says so: Widevine has none then."""
    from app.providers import fastchannels
    if entry.get("widevine"):
        entry = entry["widevine"] if system == "widevine" else {k: v for k, v in entry.items() if k != "widevine"}
    found = pvr.relay_drm(provider, entry)
    dash = entry.get("manifest_kind") == "dash"
    # A DASH manifest FastChannels serves itself can be passed on (manifest()); an HLS one's playlists stay with it.
    if system not in found or (entry.get("manifest_own") and not dash) or (system == "fairplay" and dash):
        return None
    stored = found[system][1]["license_url"]
    if len(found) > 1 and (system != "fairplay" or "/fairplay/" not in stored.partition("?")[0]):
        return None
    block = fastchannels._catalog_drm(fastchannels.base(provider), entry)
    out = {"manifest": block["manifest_url"], "license": at_fastchannels(provider, stored),
           "headers": {k: v for k, v in block.get("license_headers", {}).items() if k.strip().lower() not in FRAMING}}
    if system == "fairplay":
        out["certificate"] = at_fastchannels(provider, entry.get("server_certificate_url") or "")
        out["inline"] = entry.get("server_certificate") or ""
        if not (out["certificate"] or out["inline"]):
            return None
    return out if out["license"] else None


def _listed(segments):
    """True for a SegmentList that names every file itself: one without an address is a range of the base address."""
    if segments is None:
        return False
    named = {"SegmentURL": "media", "Initialization": "sourceURL"}
    files = [(child.tag.rpartition("}")[2], child) for child in segments]
    files = [(name, child) for name, child in files if name in named]
    return any(name == "SegmentURL" for name, _ in files) and all(child.get(named[name]) for name, child in files)


def _stands_alone(provider, body, history=None):
    """True for a DASH manifest that means the same served from coax: every address in it is complete, on the public
    internet and not FastChannels'. When supplied, history collects the validated root's window."""
    from app.netguard import _local_host
    from app.providers import fastchannels
    try:
        root = ET.fromstring(body)
    except (ET.ParseError, ValueError, LookupError):
        return False
    if root.tag.rpartition("}")[2] != "MPD":
        return False
    home = fastchannels.http_origin(urlsplit(fastchannels.base(provider)))
    here = "http://manifest.invalid/"   # stands for the manifest's own address: nothing may resolve onto it
    hosts = {}

    def public(address):
        parts = urlsplit(address)
        if parts.scheme not in ("http", "https") or parts.netloc == "manifest.invalid":
            return False
        if parts.netloc not in hosts:
            hosts[parts.netloc] = fastchannels.http_origin(parts) != home and not _local_host(address)
        return hosts[parts.netloc]

    def walk(element, base, templated):
        name = element.tag.rpartition("}")[2]
        children = {child.tag.rpartition("}")[2]: child for child in element}
        if "BaseURL" in children:
            base = urljoin(base, (children["BaseURL"].text or "").strip())
        template = children.get("SegmentTemplate")
        templated = templated or (template is not None and template.get("media") is not None) \
            or _listed(children.get("SegmentList"))
        # A Representation with no template and no list is itself a file under the base address.
        if name == "Representation" and not templated and not public(base):
            return False
        if name in ("BaseURL", "Location", "PatchLocation") and not public(urljoin(base, (element.text or "").strip())):
            return False
        for key, value in element.attrib.items():
            if key.rpartition("}")[2] in ("media", "initialization", "sourceURL", "index", "href") \
                    and not public(urljoin(base, value)):
                return False
        # A clock the player asks over HTTP ("direct" holds the time itself, "ntp" names no web address).
        if name == "UTCTiming" and (element.get("schemeIdUri") or "").startswith("urn:mpeg:dash:utc:http-") \
                and not all(public(urljoin(base, value)) for value in (element.get("value") or "").split()):
            return False
        return all(walk(child, base, templated) for child in element)

    try:
        valid = walk(root, here, False)
        if valid and history is not None:
            history.append(dash_history(root))
        return valid
    except (ValueError, RecursionError):
        return False


def _ask(step, method, provider, url, data=None, headers=None, deadline=None):
    """FastChannels' answer: the body, or for the manifest the address it redirects to (the body, as bytes, when it
    serves the manifest itself)."""
    import urllib3
    from app.providers import net
    end = time.monotonic() + DEADLINE
    if deadline is not None:
        end = min(end, deadline)
    resp = None
    try:
        resp = net.send(method, url, provider, label=step, deadline=end, data=data, follow=False, stream=True,
                        headers=None if data is None else dict({"Content-Type": "application/octet-stream"}, **headers))
        if step == "manifest" and resp.is_redirect:
            return urljoin(url, resp.headers["Location"])
        if resp.status_code != 200:
            raise RelayError("%s: FastChannels answered HTTP %d" % (step, resp.status_code), resp.status_code)
        body = net.read_body(resp, end, step, MAX_MANIFEST if step == "manifest" else MAX_ANSWER)
    except (net.ProviderError, urllib3.exceptions.HTTPError, OSError, ValueError):
        raise RelayError("%s: FastChannels did not answer" % step) from None
    finally:
        if resp is not None:
            resp.close()
    if not body:
        raise RelayError("%s: FastChannels sent an empty answer" % step)
    return body


def probe_hls(provider, url, kept):
    """Return (starts in the past, can relay without the start tag). Cookies and variables require direct play.
    Keep the measured duration even when the source must be played directly."""
    jar = requests.cookies.RequestsCookieJar()

    def read(address):
        _code, body, at, _part = renditions.read(provider, address, url, renditions.MAX_PLAYLIST, cookies=jar,
                                                 seconds=PROBE_DEADLINE)
        return body.decode("utf-8-sig", "replace"), at

    try:
        text, at = read(url)
        lines = [line.strip() for line in text.splitlines()]
        version = next((after for tag, after in zip(lines, lines[1:]) if tag.startswith("#EXT-X-STREAM-INF:")), None)
        if version:
            text += "\n" + read(urljoin(at, version))[0]   # either can carry the tag, or what coax cannot pass on
    except (renditions.RenditionError, ValueError) as exc:
        log.info("could not see where a FairPlay stream starts, so it is played at the source: %s",
                 exc if isinstance(exc, renditions.RenditionError) else "a broken address")
        return False, False
    if (seconds := rewind.hls_history(text)) is not None:
        kept.append(seconds)
    if "#EXT-X-ENDLIST" in text:
        return False, False
    if not rewind.hls_starts_in_past(text):
        return False, False
    if jar or "#EXT-X-DEFINE" in text:
        log.info("a FairPlay stream that starts in the past is played at the source: it needs %s",
                 "its own cookie" if jar else "playlist variables")
        return True, False
    return True, True


def _over_limit(limit, height, rate):
    """Unknown height or bandwidth cannot satisfy a limit on that value."""
    return any(most and (not value.isdigit() or int(value) > most)
               for most, value in ((limit[0], height), (limit[1] * 1000, rate)))


def warp_playlist(text, url, name, limit=None):
    """(text, whether it is a master playlist) of an HLS playlist read from url, with name(address, ending) in place of
    each web address. A key's own (FairPlay's skd://, Widevine's data:) stays: the player asks coax's license address. limit: (max height,
    max kbps), 0 for none; versions above it are left out of a master playlist."""
    text = text.lstrip("\ufeff")
    if not text.startswith("#EXTM3U"):
        raise RelayError("playlist: the source sent no playlist")
    if "#EXT-X-DEFINE" in text:
        raise RelayError("playlist: the source's addresses hold variables")

    def own(address, ending=None):
        try:
            address = urljoin(url, address)
        except ValueError:   # its text can hold the address
            raise RelayError("playlist: the source names a broken address") from None
        return name(address, ending) if address.lower().startswith(("http://", "https://")) else address

    def over(attrs):
        height = attrs.get("RESOLUTION", ("",))[0].lower().partition("x")[2]
        rate = attrs.get("BANDWIDTH", ("",))[0]
        return _over_limit(limit, height, rate)

    out, version, left, master = [], None, 0, False   # version: whether the next address is a version to keep
    for line in map(str.strip, text.splitlines()):
        tag, _, rest = line[1:].partition(":")
        if not line.startswith("#"):
            if line and version is not False:
                out.append(own(line, "m3u8" if version else None))
            version = None if line else version
        elif tag in TAGS:
            attrs = output._hls_attr_spans(rest) if tag in LISTS or tag in ("EXT-X-KEY", "EXT-X-SESSION-KEY", "EXT-X-MAP") else {}
            if tag in ("EXT-X-STREAM-INF", "EXT-X-I-FRAME-STREAM-INF"):
                keep = not (limit and over(attrs))
                if tag == "EXT-X-STREAM-INF":
                    master, version, left = True, keep, left + keep
                if not keep:
                    continue
            if "URI" in attrs:
                address, start, end = attrs["URI"]
                rest = rest[:start] + own(address, "track.m3u8" if tag in LISTS else None) + rest[end:]
                line = "#%s:%s" % (tag, rest)
            out.append(line)
    if master and not left:
        raise RelayError("playlist: every version is above the quality limit")
    return "\n".join(out) + "\n", master


def _xml(element, spaces, top=True, default=""):
    """The element as text. spaces: {namespace: its prefix}, all declared on the first element."""
    def named(name):
        space, _, local = name[1:].rpartition("}") if name.startswith("{") else ("", "", name)
        return "%s:%s" % (spaces[space], local) if spaces.get(space) else local

    tag = named(element.tag)
    declared = [" xmlns%s=%s" % (":" + prefix if prefix else "", quoteattr(space))
                for space, prefix in spaces.items() if top and prefix != "xml"]
    # Event payloads may leave the MPD namespace with xmlns="" and re-enter it later.
    namespace = element.tag[1:].partition("}")[0] if element.tag.startswith("{") else ""
    if ":" not in tag and namespace != default:
        default = namespace
        if not top:
            declared.append(" xmlns=" + quoteattr(default))
    attrs = [" %s=%s" % (named(key), quoteattr(value)) for key, value in element.attrib.items()]
    return "<%s%s>%s%s</%s>%s" % (tag, "".join(declared + attrs), escape(element.text or ""),
                                 "".join(_xml(child, spaces, False, default) for child in element), tag,
                                 "" if top else escape(element.tail or ""))


FILES = ("SegmentURL", "Initialization", "RepresentationIndex", "BitstreamSwitching")   # a DASH element that names a file
CLOCK_KEPT = 600   # seconds before a source's clock is asked again
CLOCK_FAILED = 60  # the same after one that did not answer or said no time


def clock_time(text):
    """Unix seconds of what a clock answered (an xs:dateTime, as http-xsdate and http-iso send it), or None."""
    try:
        return timestamp(text)
    except ValueError:
        return None


def warp_mpd(provider, body, url, name, limit=None, ahead=None, history=None):
    """(a DASH manifest (bytes) read from url, where the source says to read it next or None). In place of every address
    in it is coax's, as name() gives it, resolved (a clock's is the time itself: coax's, plus ahead(its address) seconds): it has only local timing and single-file BaseURLs, and no
    Location, which is coax's to follow. name(address, ending) is coax's address of one file, and
    name(address, "dir", rest) that of rest under an address ending in "/": a template ($Number$, $Time$) names files
    coax cannot list, so what it has before its first $ is named once. ContentProtection stays as the source sent it.
    limit: (max height, max kbps), 0 for none; the pictures above it are left out."""
    spaces, root = {"http://www.w3.org/XML/1998/namespace": "xml"}, None
    try:
        for event, item in ET.iterparse(io.BytesIO(body), ("start-ns", "start")):
            if event == "start":
                root = item if root is None else root
            elif item[1] and item[1] not in spaces:   # the prefix as the source wrote it: players look for cenc:pssh by that name
                prefix = item[0]
                index = len(spaces)
                while prefix in spaces.values():
                    prefix = "n%d" % index
                    index += 1
                spaces[item[1]] = prefix
    except (ET.ParseError, ValueError, LookupError):
        root = None
    if root is None or _local(root) != "MPD":
        raise RelayError("manifest: the source sent no DASH manifest")
    if history is not None:
        history.append(dash_history(root))
    # A nested default namespace must not change the namespace of an unqualified root.
    if not root.tag.startswith("{"):
        for uri, prefix in spaces.items():
            if not prefix:
                spaces[uri] = next("n%d" % i for i in range(len(spaces) + 1) if "n%d" % i not in spaces.values())
    hosts, moved = {}, []

    def own(address, ending=None, name=name):
        try:
            host = urlsplit(address)[:2]
        except ValueError:
            raise RelayError("manifest: the source names a broken address") from None
        if host not in hosts:   # looked up once: a manifest names the same one hundreds of times
            hosts[host] = public(address) and not at_fastchannels(provider, address)
        if not (hosts[host] and address.isascii()):
            raise RelayError("manifest: the source names an address coax does not read")
        head = address.partition("$")[0]
        if head == address:
            return name(address, ending)
        cut = head.partition("?")[0].rfind("/") + 1
        if not urlsplit(address[:cut]).netloc:
            raise RelayError("manifest: the source names a broken address")
        return name(address[:cut], "dir", address[cut:])

    def join(base, address):
        try:
            return urljoin(base, address.strip())
        except ValueError:   # its text can hold the address
            raise RelayError("manifest: the source names a broken address") from None

    def over(representation, group):
        height, rate = representation.get("height") or group.get("height") or "", representation.get("bandwidth") or ""
        return _over_limit(limit, height, rate)

    # Every period needs playable video within the limit, including ad breaks.
    for period in [item for item in root.iter() if _local(item) == "Period"] if limit else ():
        pictures = left = 0
        for group in [item for item in period if _local(item) == "AdaptationSet"]:
            versions = [item for item in group if _local(item) == "Representation"]
            trick = any(_local(item) in ("EssentialProperty", "SupplementalProperty")
                        and item.get("schemeIdUri") == "http://dashif.org/guidelines/trickmode" for item in group)
            for version in versions:
                kind = group.get("contentType") or version.get("mimeType") or group.get("mimeType") or ""
                # With no declared type, require evidence of audio or captions before exempting it.
                codec = (version.get("codecs") or group.get("codecs") or "").lower()
                other = codec.startswith(("mp4a", "ac-3", "ec-3", "opus", "flac", "stpp", "wvtt"))
                if kind.startswith("video") or (kind in ("", "application/mp4") and not other):
                    pictures += int(not trick)
                    if over(version, group):
                        group.remove(version)
                    else:
                        left += int(not trick)
            if versions and not any(_local(item) == "Representation" for item in group):
                period.remove(group)
        if pictures and not left:
            raise RelayError("manifest: every version is above the quality limit")

    def walk(element, base, above, listed, fixed):
        """above: the SegmentTemplate addresses the levels over this one give it, as the source wrote them. listed: a
        level over it names every file. fixed: kinds of inherited files already given an address at a higher level."""
        kind, space = _local(element), element.tag[:element.tag.rfind("}") + 1]
        if kind in ("ContentProtection", "Event"):
            return
        bases = [child for child in element if _local(child) == "BaseURL"]
        for child in [child for child in element if _local(child) == "Location"]:
            moved.append(join(url, child.text or ""))
            own(moved[-1], name=lambda *_: None)   # only whether coax reads it
            element.remove(child)
        for child in bases + [child for child in element if _local(child) in DROPPED]:
            element.remove(child)
        segments = next((child for child in element if _local(child) == "SegmentList"), None)
        if segments is not None:
            # Explicit child files replace just those inherited kinds before changing base.
            # An inherited Initialization, if any, still needs the original base.
            fixed = fixed - {_local(child) for child in segments if _local(child) in FILES}
        if segments is not None and any(_local(child) == "SegmentURL" for child in segments):
            listed = _listed(segments)   # the child list replaces the parent's files, even with byte ranges
        if bases:   # the first: the others are the same files elsewhere
            if fixed:
                raise RelayError("manifest: it names its files above the address they are under")
            base = join(base, bases[0].text or "")
        template = next((child for child in element if _local(child) == "SegmentTemplate"), None)
        if any(_local(child) in ("SegmentBase", "SegmentList") for child in element):
            above = {}   # This level replaces the inherited template with another addressing mode.
        if template is not None or any(_local(child) == "SegmentBase" for child in element):
            listed = False
        if template is None and bases and above:   # the template over it means other files under this address
            template = ET.Element(space + "SegmentTemplate")
            # Sequential readers need the inherited template before the first representation.
            element.insert(next((i for i, child in enumerate(element) if _local(child) == "Representation"), len(element)), template)
        if template is not None:
            mine = {key: template.get(key) for key in ADDRESSED if template.get(key) is not None}
            above = dict(above, **mine)
            for key in above if bases else mine:
                template.set(key, own(join(base, above[key])))
        timing = {k: v for k, v in bases[0].attrib.items() if k in ("availabilityTimeOffset", "availabilityTimeComplete")} if bases else {}
        single = kind == "Representation" and "media" not in above and not listed
        if single or timing:
            # Keep additive timing at its original level without exposing the upstream base.
            local = ET.Element(space + "BaseURL", timing)
            local.text = own(base) if single else "./"
            element.insert(0, local)
        for key, value in list(element.attrib.items()):
            if key == "{http://www.w3.org/1999/xlink}href":
                raise RelayError("manifest: parts of it are kept at another address")
            if key in ("media", "index", "sourceURL") and kind in FILES:   # elsewhere it is not an address (an event's)
                element.set(key, own(join(base, value)))
        # A clock the player asks over HTTP: ExoPlayer takes its address as it is, so one beside the manifest would
        # not do. It gets the time itself ("direct"): the source's, as far as ahead() knows it, else coax's.
        scheme = (element.get("schemeIdUri") or "") if kind == "UTCTiming" else ""
        if scheme.startswith("urn:mpeg:dash:utc:http-"):
            told = scheme.startswith(("urn:mpeg:dash:utc:http-xsdate:", "urn:mpeg:dash:utc:http-iso:"))   # the body is the time
            named = (element.get("value") or "").split()   # none: coax's own time
            offset = 0.0
            if ahead and told and named:
                try:
                    address = join(base, named[0])
                    if public(address) and not at_fastchannels(provider, address):
                        offset = ahead(address)
                except (ValueError, RelayError):
                    log.info("ignoring an invalid DASH clock address")
            now = time.time() + offset
            element.attrib.update(schemeIdUri="urn:mpeg:dash:utc:direct:2014", value=time.strftime(
                "%Y-%m-%dT%H:%M:%S", time.gmtime(now)) + ".%03dZ" % (now % 1 * 1000))
        fixed = fixed | {_local(item) for child in element
                         if _local(child) in ("SegmentList", "SegmentBase", "SegmentTemplate")
                         for item in child.iter() if item is not child
                         and any(key in item.attrib for key in ("media", "index", "sourceURL"))}
        for child in list(element):
            if kind != "Representation" or _local(child) != "BaseURL":   # not the one just made
                walk(child, base, above, listed, fixed)

    try:
        walk(root, url, {}, False, set())
        return ('<?xml version="1.0" encoding="UTF-8"?>\n' + _xml(root, spaces)).encode(), moved[0] if moved else None
    except RecursionError:
        raise RelayError("manifest: the source sent no DASH manifest") from None


def under(base, rest, query=""):
    """The address of rest, a template as a player filled it in, under an address warp_mpd named. Never one outside it."""
    url = base + rest + ("?" + query if query else "")
    try:
        sent, top = (requests.Request("GET", address).prepare().url for address in (url, base))
    except (requests.RequestException, ValueError):
        sent = top = ""
    if not top or not sent.startswith(top) or any(part in (".", "..") for part in re.split(r"[/\\]", unquote(rest))):
        raise RelayError("stream: the player asked for an address outside the one coax named")
    return url


class Relay:
    def __init__(self):
        self._lock = threading.Lock()
        self._certificates = {}   # (provider id, server, source) -> (until, bytes)
        self._cookies = {}        # where a WARP play's stream is from -> [last used, its cookie jar]
        self._clocks = {}         # a source's clock address -> (when asked, source time minus monotonic time or None, seconds it is kept)
        self._plays = {}          # viewer() -> the play
        self._left = {}           # viewer() -> when it last went on to something else (monotonic)
        self._sources = {}        # (user, device id or address, channel, system) -> (until, stream, WARP token)
        self._failures = {}       # a line about a failure -> until when it is not logged again

    def source(self, play, sources, starts, *, viewer, expected=None):
        """Which of the streams in `sources` a play gets: the first when it starts, then always the same. None when that
        one is gone: the app starts again."""
        now = time.monotonic()
        with self._lock:
            self._sources = {k: v for k, v in self._sources.items() if v[0] > now}
            kept = None if starts else self._sources.get(play)
            source = kept[1] if kept else next(iter(sources), None)
            current = self._plays.get(viewer)
            if starts:
                if current is None or current is not expected or current["source"] != source:
                    return None
            elif (current and current["seen"] + HELD_FOR > now
                  and (current["user"], current["uid"], current["system"]) == (play[0], *play[2:])):
                # A license can arrive between the claim and the manifest pin.
                source = current["source"] or source
            if source not in sources:
                return None
            # A license can restore an expired WARP hold before the next MPD.
            token = current.get("warp_token") if starts else kept[2] if kept else None
            self._sources[play] = (now + SOURCE_FOR, source, token)
            return source

    def is_news(self, line):
        """Whether the log has not had this line in the last minute: a player asks again every few seconds."""
        now = time.monotonic()
        with self._lock:
            self._failures = {k: v for k, v in self._failures.items() if v > now}
            if line in self._failures:
                return False
            self._failures[line] = now + 60
            return True

    def manifest(self, provider, found, deadline=None, history=None):
        """The source's manifest address, to redirect the player to: only ever one on the public internet. Or the
        manifest itself (bytes) when FastChannels serves it and it can be passed on. In that case history,
        if supplied, receives the window from the validated DASH manifest."""
        url = found["manifest"]
        if at_fastchannels(provider, url):
            url = _ask("manifest", "GET", provider, url, deadline=deadline)
            if isinstance(url, bytes):
                if not _stands_alone(provider, url, history):
                    raise RelayError("manifest: FastChannels answered HTTP 200")
                return url
        if not public(url):
            raise RelayError("manifest: FastChannels gave no public address")
        return url

    def certificate(self, provider, entry, found):
        if not found["certificate"]:
            try:
                return base64.b64decode(found["inline"])
            except ValueError:
                raise RelayError("certificate: the stored certificate cannot be read") from None
        source = (entry.get("xmltv_id") or "").partition(".")[0] or found["certificate"]
        key, now = (provider["id"], provider.get("server"), source), time.monotonic()
        with self._lock:
            self._certificates = {k: v for k, v in self._certificates.items() if v[0] > now}
            if key in self._certificates:
                return self._certificates[key][1]
        body = _ask("certificate", "GET", provider, found["certificate"])
        with self._lock:
            self._certificates[key] = (now + CERTIFICATE_FOR, body)
        return body

    def license(self, provider, found, key_request):
        return _ask("license", "POST", provider, found["license"], key_request, found["headers"])

    def ahead(self, address, read):
        """Seconds the clock at address is ahead of coax's own. read(address) is its answer, asked once in CLOCK_KEPT.
        One that does not answer or says no time keeps what it last said, 0.0 before that, and is asked again after
        CLOCK_FAILED: the play goes on."""
        def offset(sample):
            # A wall clock correction must not move the estimated source clock.
            return 0.0 if sample[1] is None else (sample[1] + time.monotonic()) - time.time()

        now = time.monotonic()
        with self._lock:
            kept = self._clocks.get(address)
        if kept is None or not 0 <= now - kept[0] < kept[2]:
            try:
                told = clock_time(read(address))
                if told is None:
                    log.info("a DASH clock returned no valid time, using the last known offset")
            except (renditions.RenditionError, RelayError) as exc:
                told = None
                log.info("the clock a DASH manifest names did not answer (%s); the last one known is sent", exc)
            after = time.monotonic()
            previous = kept
            kept = (after, told - (now + after) / 2, CLOCK_KEPT) if told is not None else \
                (after, kept[1] if kept else None, CLOCK_FAILED)
            with self._lock:
                current = self._clocks.get(address)
                if told is None and current is not None and current is not previous:
                    return offset(current)   # a concurrent refresh finished while this one failed
                # A clock due for refresh still needs its offset if the next request fails.
                self._clocks.pop(address, None)
                if len(self._clocks) >= 256:
                    del self._clocks[next(iter(self._clocks))]   # least recently refreshed
                self._clocks[address] = kept
        return offset(kept)

    def cookies(self, origin):
        """The cookies of one stream read through WARP, as a player keeps them: Fubo's CDN names its access token in one
        on the master playlist and refuses everything after it without."""
        now = time.monotonic()
        with self._lock:
            self._cookies = {k: v for k, v in self._cookies.items() if now - v[0] < renditions.KEEP}
            jar = self._cookies.setdefault(origin, [now, requests.cookies.RequestsCookieJar()])
            jar[0] = now
            return jar[1]

    def _drop_ended(self, now):
        self._plays = {k: p for k, p in self._plays.items() if p["seen"] + HELD_FOR > now}
        self._left = {k: at for k, at in self._left.items() if at + PLAY_FOR > now}   # no answer takes as long

    @staticmethod
    def viewer(user, device, ip):
        """Whose play it is: the device, whichever profile it is on, or without one the user at this address."""
        return (device["id"],) if device else (user, ip)

    def current(self, viewer):
        """Identity for a pending request. A restart replaces the row even on the same channel."""
        with self._lock:
            self._drop_ended(time.monotonic())
            return self._plays.get(viewer)

    def refresh(self, viewer, play, uid, system, warp_token=None, source=None):
        with self._lock:
            if play is None or self._plays.get(viewer) is not play or play["uid"] != uid or play["system"] != system:
                return False
            if play.get("warp_token") != warp_token or (source is not None and play["source"] != source):
                return False
            play["seen"] = time.monotonic()
            return True

    def _eligible_locked(self, viewer, play, arrival_uid, handoff, until, now):
        # Only explicit handoffs match the ad break. A heartbeat can revive even a backup.
        # A delayed license answer can update the source on the same play during a join.
        if handoff is not None and (play is None or (play["uid"], play["source"]) != handoff):
            return False
        return (self._plays.get(viewer) is play and (until is None or now < until)
                and (play is None or play["uid"] != arrival_uid or play["seen"] + PLAY_FOR <= now))

    def eligible(self, viewer, play, *, arrival_uid=None, handoff=None, until=None):
        with self._lock:
            return self._eligible_locked(viewer, play, arrival_uid, handoff, until, time.monotonic())

    def switched(self, viewer, play, *, arrival_uid=None, handoff=None, until=None):
        """A successful bridge tune supersedes pending answers, even if there was no direct play."""
        with self._lock:
            now = time.monotonic()
            if not self._eligible_locked(viewer, play, arrival_uid, handoff, until, now):
                return False
            self._left[viewer] = now
            self._plays.pop(viewer, None)
            return True

    def ended(self, user, device, ip, play=None):
        """The device plays something else now, or this play (from note) did not start: a later one stays."""
        key = self.viewer(user, device, ip)
        with self._lock:
            if play is None:
                self._left[key] = time.monotonic()
            if play is None or self._plays.get(key) is play:
                self._plays.pop(key, None)

    def audience(self, uid, source):
        """Recent viewers of this exact feed, across key systems. Long license holds still count for capacity."""
        now = time.monotonic()
        with self._lock:
            return {k for k, p in self._plays.items() if p["uid"] == uid and p["source"] == source
                    and p["seen"] + PLAY_FOR > now}

    def held(self):
        """[(key, channel, provider id, stream id)] of the plays that count toward their source's limit (Hub.outside)."""
        with self._lock:
            self._drop_ended(time.monotonic())
            return [(k, p["channel"], *p["source"]) for k, p in self._plays.items() if p["source"]]

    def note(self, user, device, ip, uid, channel, system, source=None, asked=0, *,
             restore=False, warp_token=None, expected=..., start_at=0, mpd=False, home_user=False):
        """A device starts a play of source (provider id, stream id), or got a manifest or a key. It plays one channel at
        a time, so another channel takes its row. asked: when this was asked for (monotonic); an answer to a player the
        device has left since is no play."""
        key, now = self.viewer(user, device, ip), time.monotonic()
        with self._lock:
            self._drop_ended(now)
            if self._left.get(key, 0) > (start_at or asked) > 0:
                return None
            play = self._plays.get(key)
            # Same-channel restarts keep Status timing. Order claims by request arrival instead.
            if play and play.get("start_at", play["started"]) > start_at > 0:
                return None
            if restore:
                pin = self._sources.get((user, device["id"] if device else ip, uid, system))
                if pin and pin[0] > now:
                    if pin[1] != source or (mpd and pin[2] != warp_token):
                        return None
                    warp_token = pin[2]
                # A concurrent license or MPD can have restored this hold. An
                # explicit tune always has start_at, even on the same channel.
                if (mpd and play and "start_at" not in play and key not in self._left
                        and (play["user"], play["uid"], play["system"], play["source"], play.get("warp_token"))
                        == (user, uid, system, source, warp_token)):
                    return play
            if expected is not ...:
                # A pending playlist or key may renew only the play and source it asked for.
                if play is not expected or (play and (play["uid"], play["system"], play["source"]) != (uid, system, source)):
                    return None
            if restore and (play is not None or key in self._left):
                return None   # only a missing row after expiry or a server restart
            if play and play["uid"] != uid and play["started"] > asked > 0:
                return None     # the device plays another channel since
            if (asked and play and play["uid"] == uid and play["system"] == system and play["source"] == source
                    and play["seen"] + PLAY_FOR <= now):
                # A key can be the first request after a pause. Restart Status timing, but keep
                # the manifest's play identity and WARP token until the source hold ends.
                play["started"] = now
                play.pop("app", None)
                play.pop("app_before", None)
            elif play is None or play["uid"] != uid or play["seen"] + PLAY_FOR <= now:
                play = self._plays[key] = {"uid": uid, "started": now}
            elif not asked:     # started once more: when the first start fails, this one stays (ended)
                play = self._plays[key] = dict(play, app_before=play.get("app"))
                play.pop("app", None)
            if not asked:
                play["start_at"] = start_at or now
            if not asked or restore:
                play["warp_token"] = warp_token
            play.update(user=user, home_user=home_user, coax_device=device["id"] if device else None,
                        device=device["name"] if device else "", client_ip=ip, channel=channel,
                        system=system, source=source, seen=now)
            return play

    def reported(self, user, device, ip, uid, app_play, ended):
        """The device's app reports this play itself (app.playing): Status has its report in place of this row, and the
        play counts toward its source's limit until the app says it is over. app_play: the app's own id of it, so the
        late end of the play before does not end one started since."""
        key = self.viewer(user, device, ip)
        with self._lock:
            play = self._plays.get(key)
            if not play or play["uid"] != uid:
                return
            if not ended:
                play.update(app=app_play, app_before=None, seen=time.monotonic())   # the same play goes on
            elif play.get("app", app_play) == app_play != play.get("app_before"):
                self._left[key] = time.monotonic()
                self._plays.pop(key)

    def plays(self):
        """The rows of the Status page."""
        now = time.monotonic()
        with self._lock:
            self._drop_ended(now)
            return [{"key": "%s~%s" % (p["user"], k[-1]), "seconds": round(now - p["started"], 1),
                     **{f: v for f, v in p.items() if f not in ("started", "start_at", "seen", "source", "app_before", "warp_token")}}
                    for k, p in self._plays.items() if p["seen"] + PLAY_FOR > now and "app" not in p]
