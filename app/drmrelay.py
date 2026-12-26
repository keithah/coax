"""The DRM relay (/client/v1/drm): a FastChannels channel's manifest address, certificate and keys, so an app plays the
source's own encrypted stream without reaching FastChannels, at home or away.

Addresses come only from the provider's server and what fastchannels.resolve stored for the channel, never from the
request, and no redirect is followed. The video goes from the source to the player: no engine and no line slot.
"""
import base64
import threading
import time
import xml.etree.ElementTree as ET
from urllib.parse import urljoin, urlsplit

from app import pvr

DEADLINE = 20
MAX_KEY_REQUEST = 128 << 10
MAX_ANSWER = 1 << 20
MAX_MANIFEST = 4 << 20   # an MPD with an ad period per break
CERTIFICATE_FOR = 3600
FRAMING = ("host", "content-length", "transfer-encoding", "connection")   # the request's own, never a stored one
PLAY_FOR = 120   # a play has no end coax can see: it leaves Status this long after its last manifest or license


class RelayError(Exception):
    """What went wrong, naming the step. Never the upstream's answer or address. status is FastChannels' HTTP status when
    it is what went wrong, else 0."""

    def __init__(self, text, status=0):
        super().__init__(text)
        self.status = status


def _at_fastchannels(provider, address):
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
    from app.plexserver.server import _local_host
    return url.isascii() and url.lower().startswith(("http://", "https://")) and not _local_host(url)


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
    out = {"manifest": block["manifest_url"], "license": _at_fastchannels(provider, stored),
           "headers": {k: v for k, v in block.get("license_headers", {}).items() if k.strip().lower() not in FRAMING}}
    if system == "fairplay":
        out["certificate"] = _at_fastchannels(provider, entry.get("server_certificate_url") or "")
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


def _stands_alone(provider, body):
    """True for a DASH manifest that means the same served from coax: every address in it is complete, on the public
    internet and not FastChannels'."""
    from app.plexserver.server import _local_host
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
        return walk(root, here, False)
    except (ValueError, RecursionError):
        return False


def _ask(step, method, provider, url, data=None, headers=None):
    """FastChannels' answer: the body, or for the manifest the address it redirects to (the body, as bytes, when it
    serves the manifest itself)."""
    import urllib3
    from app.providers import net
    end = time.monotonic() + DEADLINE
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


class Relay:
    def __init__(self):
        self._lock = threading.Lock()
        self._certificates = {}   # (provider id, server, source) -> (until, bytes)
        self._plays = {}          # (user, device id or address) -> the play

    def manifest(self, provider, found):
        """The source's manifest address, to redirect the player to: only ever one on the public internet. Or the
        manifest itself (bytes) when FastChannels serves it and it can be passed on."""
        url = found["manifest"]
        if _at_fastchannels(provider, url):
            url = _ask("manifest", "GET", provider, url)
            if isinstance(url, bytes):
                if not _stands_alone(provider, url):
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

    def _drop_ended(self, now):
        self._plays = {k: p for k, p in self._plays.items() if p["seen"] + PLAY_FOR > now}

    def note(self, user, device, ip, uid, channel, system):
        """A device got a manifest or a key. It plays one channel at a time, so another channel takes its row."""
        key, now = (user, device["id"] if device else ip), time.monotonic()
        with self._lock:
            self._drop_ended(now)
            play = self._plays.get(key)
            if play is None or play["uid"] != uid:
                play = self._plays[key] = {"uid": uid, "started": now}
            play.update(user=user, device=device["name"] if device else "", client_ip=ip, channel=channel,
                        system=system, seen=now)

    def plays(self):
        """The rows of the Status page."""
        now = time.monotonic()
        with self._lock:
            self._drop_ended(now)
            return [{"key": "~".join(k), "seconds": round(now - p["started"], 1),
                     **{f: v for f, v in p.items() if f not in ("started", "seen")}} for k, p in self._plays.items()]
