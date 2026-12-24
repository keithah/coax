"""What FastChannels' own log says about a failed channel, and the cleaning of any text FastChannels wrote.

FastChannels (FC) masks only its debug lines. From INFO up its log holds addresses with tokens, answer bodies and
viewers' IP addresses, so nothing of a line leaves this module without clean(). Pure functions: fastchannels.py
does the asking.
"""

import os.path
import re
from urllib.parse import urlsplit

MASK = "********"
MAX_IN = 1000    # characters clean() reads of a text
MAX_OUT = 200    # and gives back at most

_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# requests' error text: only what went wrong is kept, never the host, port and path.
_POOL = re.compile(r"HTTPS?ConnectionPool\(.*?(?:Caused by (\w+).*|(Read timed out).*|$)")
# What follows an HTTP status is most often the start of the answer's body ("HTTP 403: {...}", "failed (401): ...").
_STATUS = re.compile(r"(\b(?:HTTP(?:/[\d.]+)?(?:\s+[a-z]+){0,2}|status(?:[ _]code)?)\s*[:=]?\s*\d{3}\b\)?|"
                     r"\(\d{3}\)).*", re.I)
# To the end of the text: a body, JSON or HTML, cookies, an authorization header, and a password or a user's name, which
# can hold spaces.
_REST = re.compile(r"(?:\b(?:body|response|payload|content|text)\s*[=:]|[{<]|\[[\"'{\[]|"
                   r"\b[\w-]*(?:cookies?|authori[sz]ation|passw(?:or)?ds?|passphrase|pwd?|pass|user(?:[_-]?name)?|login)"
                   r"[\"']?\s*[=:]|(?<=in as )).*", re.I)
_URL = re.compile(r"([a-z][a-z0-9+.-]*://\S*)", re.I)
_VALUE = r"(?:\"[^\"]*\"?|'[^']*'?|\S+)"
_MASKED = [re.compile(p, re.I) for p in (
    r"\S*%[0-9a-f]{2}\S*",                                          # percent-encoded: an address in an address
    r"\S*@\S*",                                                     # email, user:password@host
    r"\S*\?\S+",                                                    # a query
    r"(?<!\S)(?=\S*/)(?![a-z]+/[a-z]+[^\w\s/]*(?:\s|$))\S+",        # a path, host/path; not "and/or"
    r"(?<![\w.-])[a-z][\w.-]*:\d{2,5}\b\S*",                        # host:port
    r"\b(?:[\w-]+\.)+(?:local|localdomain|lan|home|internal|arpa)\b",
    r"\b(?!status(?:_code)?\s*=)[\w-]+[\"']?\s*=\s*" + _VALUE,      # name=value, whatever its name
    r"\b(?:[\w-]*(?:token|secret|api_?key|auth|session|credential|signature|jwt|user|e-?mail|account|profile|device|"
    r"subscriber|passcode)(?:[_-]?(?:id|name|value))?|(?:[\w-]*[_-])?(?:code|otp|key|sig|sid|uid|ip|pin))"
    r"[\"']?\s*:\s*" + _VALUE,                                      # a name that tells of a secret: "token": "value"
    r"\b(?:bearer|basic|digest)\s+\S+",
    r"\b(?:user(?:name)?|account|login|profile|password|passcode)\s+(?!(?:is|isn't|was|are|has|not|does|did|cannot|agent|"
    r"account|session|and|or|to|in|with|for|required|failed|expired|refused|rejected|missing|returned|name|password)\b)" + _VALUE,
    r"\b(?:token|pin|key|code(?!\s+\d{3}\b))\s+(?:\"[^\"]*\"?|'[^']*'?|(?=\S*\d)\S+)",
    r"\beyJ[\w.-]+",                                                # JWT
    r"(?<![\w-])(?=[\w+/=~-]*\d)(?=[\w+/=~-]*[a-z])[\w+/=~-]{16,}",   # letters and digits this long: a token
    r"(?<![\w-])[a-z_+/=~-]{32,}",
    r"[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,}[\w.%]*",                  # IPv6 (and a MAC address, or a time)
    r"\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?",                            # IPv4
    r"\d{9,}",
)]
_LONG_LABEL = re.compile(r"(?=[\w-]*\d)[\w-]{16,}")
_PRIVATE = (".local", ".localhost", ".localdomain", ".lan", ".home", ".internal", ".intranet", ".private", ".corp",
            ".arpa", ".ts.net")
_IP_NAME = re.compile(r"\d{1,3}(?:[.-]\d{1,3}){3}")   # 192-168-1-60.example.net


def _address(url):
    """Scheme and host of a public address, else the mask."""
    try:
        host = urlsplit(url).hostname or ""
    except ValueError:
        host = ""
    host = host.rstrip(".,;:)]}>'\"")
    if not re.fullmatch(r"(?:[a-z0-9_-]+\.)+[a-z][a-z0-9-]*", host) or host.endswith(_PRIVATE) \
            or _IP_NAME.search(host) or any(map(_LONG_LABEL.fullmatch, host.split("."))):
        return MASK
    return url[:url.index("://")].lower() + "://" + host


def _mask(text):
    for pattern in _MASKED:
        text = pattern.sub(MASK, text)
    return text


def clean(text):
    """One short line of a text FastChannels wrote, without addresses, logins, tokens or answer bodies."""
    from app.hub import _redact   # lazy: app.hub imports the providers
    text = _ANSI.sub("", str(text))
    # First of all: an invisible character inside a token would hide it from every pattern below.
    text = "".join(" " if c.isspace() else c for c in text if c.isspace() or c.isprintable())
    if len(text) > MAX_IN:
        text = text[:MAX_IN].rpartition(" ")[0]   # never half a token, which no pattern would know
    text = _POOL.sub(lambda m: m[1] or m[2] or "", _redact(text))
    text = _REST.sub("", _STATUS.sub(r"\1", text))
    parts = _URL.split(text)
    text = "".join(_address(p) if i % 2 else _mask(p) for i, p in enumerate(parts))
    text = " ".join(text.split()).strip(" :;,-(=")
    return text if len(text) <= MAX_OUT else text[:MAX_OUT - 1].rstrip() + "…"


_LINE = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} ([A-Z]+) +app\.routes\.\S+: (.*)")
_PROXY = re.compile(r"\[([\w -]+)\] (.*)")


def _source_of(tag):
    """The source in a proxy's tag: "samsung-proxy", "free_networks proxy", "warner-tve"."""
    return re.sub(r"[ -]proxy$", "", tag).replace("-", "_")


def reason(lines, source, channel_id):
    """Why FC could not play the channel (its source's name and its id there), from FC's log lines, or "".

    Only a warning or error that names this channel of this source and stands after the newest request to play it: no
    clocks are compared, and an older reason is over. A line that names only the source can be about another of its
    channels, so it does not count, nor does a line from outside the play routes (a guide or channel check). A message's further lines (a traceback, a body) are never read."""
    if not source or not channel_id or not isinstance(lines, list):
        return ""
    named = "source=%s channel_id=%s" % (re.escape(source), re.escape(channel_id))
    request = re.compile(r"\[play\] (?:request_id=\S+ ip=\S+|request ip=\S+) %s channel_name=(.*)" % named)
    unknown = re.compile(r"\[play\] request ip=\S+ unknown channel %s/%s" % (re.escape(source), re.escape(channel_id)))
    failed = re.compile(r"\[play\] ([A-Za-z ]+?) (?:request_id=\S+ )?(?:ip=\S+ )?%s(?: channel_name=(.*)|: (.*))" % named)
    # Most proxies cut an id to 40 characters, so one that long can be the start of another channel's.
    proxied = re.compile(r"((?:[\w-]+ )+)for %s(?:: (.*)|( answered HTTP \d+).*)?" % re.escape(channel_id))
    found, title = "", None
    for line in lines:
        match = _LINE.match(line) if isinstance(line, str) else None
        if not match:
            continue
        level, message = match[1], match[2].rstrip()
        asked = request.fullmatch(message)
        if asked:
            found, title = "", asked[1]   # the channel's name, then the numbers it has in FC's playlists
            continue
        if unknown.fullmatch(message):
            found, title = "unknown channel", None
            continue
        if title is None or level not in ("WARNING", "ERROR", "CRITICAL"):
            continue
        own = failed.fullmatch(message)
        if own:
            why = own[3] or ""
            if own[2] is not None:   # "<name>: <why>", and a name can hold ": " too
                rest = own[2][len(os.path.commonprefix([title, own[2]])):]
                why = rest[2:] if rest.startswith(": ") else ""
            found = "%s: %s" % (own[1], why)
            continue
        tagged = _PROXY.fullmatch(message) if len(channel_id) < 40 else None
        if not tagged:
            continue
        tag, text = tagged[1], tagged[2]
        if tag == "browser-proxy" and text.startswith(source + " "):
            tag, text = source, text[len(source) + 1:]
        match = proxied.fullmatch(text) if _source_of(tag) == source else None
        if match:
            found = match[1].strip() + (match[3] or ": " + (match[2] or ""))
    return clean(found)
