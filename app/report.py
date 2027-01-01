"""Text for a public GitHub issue (the Report a problem button): the log and the screenshot's words with nothing that
says which IPTV service is used. FastChannels and HDHomeRun are the user's own boxes and are named; every other
provider is only "IPTV". hub._redact hides logins; this also hides header, cookie and key values, names, addresses and IPs."""
import pathlib
import re
import urllib.parse

from app.auth import DEVICE_KINDS
from app.channels_dvr import source_key
from app.hub import _learn_secrets, _redact

NAMED = {"fastchannels": "FastChannels", "hdhomerun": "HDHomeRun", "dvrhdhr": "HDHomeRun"}
# Any address at all: CDN and redirect hosts are in no setting, so none can be trusted.
_URL = re.compile(r"\b([a-z][a-z0-9+.-]{1,9})://[^\s'\"<>)\]]+", re.I)
_EMAIL = re.compile(r"[\w.+-]{1,64}@[\w-]{1,63}(?:\.[\w-]{1,63})+")   # bounded: unbounded is quadratic
_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?!\.?\d)")
_IPV6 = re.compile(r"(?<![\w:])(?:[0-9a-f]{0,4}:){2,7}[0-9a-f]{0,4}(?!\w|:\w)", re.I)   # a clock has only two colons
# A bare host name (ffmpeg: "Failed to resolve hostname x.y.tv"; requests: "host='x.y.tv'"). A last label that is a
# file type, or CamelCase (requests.exceptions.ConnectionError), is not one.
_HOST = re.compile(r"(?<![\w.-])(?<!(?<!/)/)(?:[\w-]+\.)+([A-Za-z]{2,}|xn--[\w-]+)(?![\w-]|\.\w)")
_NOT_TLD = {"py", "js", "ts", "json", "log", "txt", "xml", "html", "css", "yml", "yaml", "tmp", "png", "jpg",
            "svg", "gz", "db", "jsonl", "exceptions", "error", "timeout"}
_OWN = ("coax.", "app.", "urllib3.", "requests.")   # logger and module names, when the next label is a real one
_MODULES = {f.stem for f in pathlib.Path(__file__).parent.rglob("*") if f.suffix in (".py", "")} | {
    "audit", "dvr", "dvrmon", "health", "watch", "plex", "connectionpool", "connection", "poolmanager", "exceptions",
    "adapters"}
_COMMON_TLD = {"com", "net", "org", "tv", "io", "live", "me", "cc", "to", "xyz", "uk", "de", "nl", "co", "pro", "info",
               "app", "cloud", "site", "online", "us", "ca", "fr", "so", "md", "biz", "eu"}
# The app in a protected play's line (server._log_viewer): people name a device after themselves. Its kind stays. Bounded, as _EMAIL.
_DEVICE = re.compile(r"(\b(?:ready|failed|gave up|fallback to (?:ts|hls)) for \S+) \(.{1,120}, (%s)\)" % "|".join(DEVICE_KINDS))
_POSTAL = re.compile(r"\b(USA |CAN )(?:\d{5}|[A-Z]\d[A-Z] ?\d[A-Z]\d)\b")
# A path after a hidden host still carries its tokens ("cdn.tv:8080/token/1.ts").
_HOST_PATH = re.compile(r"(<(?:host|ip|private)>\]?(?::\d{1,5})?)/[^\s'\")<]+")
# A path with no scheme still carries its tokens (urllib3: "with url: /token/1.ts").
_PATH = re.compile(r"(?<![\w>/])(?:(?<=url: )/[^\s'\")]+|/(?:[^\s'\"/]{1,200}/){1,30}[^\s'\"/]{0,200}\.(?:ts|m3u8?|php|mp4|mkv|key)\b[^\s'\")]*)")
# "coax" is in every logger name, and a gap where it was would give the word away. A login in a URL or after "password=" still goes.
_GENERIC = {"coax", "iptv", "live", "premium", "stream", "streams", "provider", "channel", "channels", "sports", "movies",
            "backup", "line", "main", "default", "guide", "listings"}


def _host(match):
    text, tld = match.group(0), match.group(1)
    own = text.startswith(_OWN) and text.split(".")[1] in _MODULES and tld.lower() not in _COMMON_TLD
    camel = tld.lower() not in _COMMON_TLD and re.search("[a-z][A-Z]|[A-Z]{2}[a-z]", tld)   # ".cOm" is still .com
    if own or tld.lower() in _NOT_TLD or camel:
        return text
    return "<host>"


def providers_line(cfg):
    kinds = [p.get("type") for p in cfg.get("providers") or [] if p.get("enabled", True)]
    named = sorted({NAMED[k] for k in kinds if k in NAMED})
    others = sum(1 for k in kinds if k not in NAMED)
    return ", ".join(named + (["IPTV x%d (not named)" % others] if others else [])) or "none"


_PAST = (set(), set(), set())   # what earlier configs named: the log outlives a rename or delete


def remember(old_cfg, _new_cfg=None):
    """Config listener."""
    for past, words in zip(_PAST, _words(old_cfg)):
        past.update(words)


def _words(cfg):
    """(exact words, provider names, other names) in one config that point at a service or a person."""
    found, names, labels = set(), set(), set()
    for p in cfg.get("providers") or []:
        if p.get("type") not in NAMED:
            names.add(str(p.get("name") or ""))
        found.add(str(p.get("external_token") or ""))
        lines = p.get("lines") or []
        for url in [p.get(k) for k in ("server", "m3u_url", "xmltv_url")] + [line.get("server") for line in lines]:
            url = str(url or "")
            found.add(urllib.parse.urlsplit(url if "//" in url else "//" + url).hostname or "")
        for line in lines:
            found.update(str(line.get(k) or "") for k in ("name", "username", "password"))
    found.update(str((cfg.get("mail") or {}).get(k) or "") for k in ("host", "user", "password"))
    for source in cfg.get("xmltv_sources") or []:
        labels.add(str(source.get("name") or ""))
        found.add(urllib.parse.urlsplit(str(source.get("url") or "")).hostname or "")
    for lineup in cfg.get("lineups") or []:   # people name a lineup after the service
        labels.add(str(lineup.get("name") or ""))
        if lineup.get("id") not in (None, "", "main"):
            found.update((str(lineup["id"]), source_key(lineup["id"]), source_key(lineup["id"], "hls")))
    return found, names, labels


def _terms(cfg, accounts):
    """Patterns for those words, longest first so a part never survives its whole."""
    found, names, labels = (now | past for now, past in zip(_words(cfg), _PAST))
    found.update(str(a) for a in accounts)
    skip = _GENERIC | {"line 1", "line 2", "line 3"} | {v.lower() for v in NAMED.values()}
    terms = {re.escape(t): len(t) for t in found if len(t) >= 3 and t.lower() not in skip}
    for name in names | labels:
        if name.lower() in skip:
            continue
        words = re.findall(r"[^\W_]+", name)
        if len("".join(words)) >= 2:   # "Acme TV" also as AcmeTV, Acme-TV, ACME_TV
            terms[r"[\W_]{0,3}".join(map(re.escape, words))] = len(name)
        if name in names:   # a provider's brand alone too; not "room" from a lineup called Living Room
            terms.update((re.escape(w), len(w)) for w in words if len(w) >= 4 and w.lower() not in skip)
    return sorted(terms, key=terms.get, reverse=True)

# Both run on the raw text: the URL rule would swallow the key in "url|Authorization=Bearer x".
# A header, a cookie list or "Bearer x" has no one end, so the rest of the line goes.
_HEADER = re.compile(r"((?:authorization|cookie)[\"']?[ \t]*(?:[:=]|%3a|%3d)|\bbearer(?:[ \t]|%20)).*", re.I)
# Only the value of a key goes, so the error after it stays. A word alone ("wrong password") is no key.
_KEYED = re.compile(r"((?:api[-_]?key|license_key|token|secret|passw(?:or)?d|session(?:_?id)?|(?<![a-z0-9])(?:auth|sig|signature|hmac|hdnts|kid|key|jwt))"
                    r"\\*[\"']?[ \t]*(?:[:=]|%3a|%3d)"
                    r"[ \t]*(?:\\+[\"'])?)(\"[^\"\n]*\"|'[^'\n]*'|[^\s&,;|\"'<>\\]+)", re.I)

# Start once per run and commit to its first possible header, even in "eyJ-eyJ-..." without dots.
_JWT = re.compile(r"(?<![\w-])(?>([\w-]*?)\beyJ)[\w-]+\.[\w-]+\.[\w-]+")     # a signed token alone, with no key in front


def scrubber(cfg, accounts=()):
    """A function that cleans one string."""
    _learn_secrets(cfg)
    terms = _terms(cfg, accounts)
    words = re.compile(r"(?<![A-Za-z0-9])(?:%s)(?![A-Za-z0-9])" % "|".join(terms), re.I) if terms else None

    def scrub(text):
        text = _KEYED.sub(r"\1********", _HEADER.sub(r"\1 <removed>", str(text)))
        text = _JWT.sub(r"\1********", _redact(_DEVICE.sub(r"\1 (\2)", text)))
        text = _URL.sub(r"\1://<address>", text)
        text = _PATH.sub("<path>", text)
        if words:
            text = words.sub("<private>", text)
        text = _EMAIL.sub("<email>", text)
        text = _IPV4.sub("<ip>", text)
        text = _IPV6.sub(lambda m: "<ip>" if "::" in m.group(0) or m.group(0).count(":") > 3 else m.group(0), text)
        text = _POSTAL.sub(r"\1<postal>", _HOST.sub(_host, text))
        return _HOST_PATH.sub(r"\1/<path>", text)
    return scrub
