"""Why FastChannels could not play a channel or read a source, in coax's own words.

FastChannels (FC) masks only its debug lines: its log and a source's last_error can hold addresses with tokens, answer
bodies and viewers' IP addresses. So nothing FC wrote leaves this module: a message only picks one of the fixed
sentences below, and at most an HTTP status is put into one. Pure functions: fastchannels.py does the asking.
"""

import re

_NO_DRM = "FastChannels has no DRM bridge set up, and this stream needs one."
_GONE = "FastChannels says this channel is gone at its source."


def _table(*rows):
    return [(re.compile(pattern, re.I), sentence) for pattern, sentence in rows]


# The first row that fits counts. Whole phrases, never a word such as "timeout" or "sign-in", which other failures and
# titles hold too.
_STREAM = _table(
    (r"\bhas ended\b", "FastChannels says this event is over."),
    (r"stream isn.t up yet|hasn.t started yet|not started yet|no live stream yet|no stream for this event yet|"
     r"off the air right now|has no live feed right now|no current broadcast|no local\b.{0,9}stream right now",
     "FastChannels says this channel is not on the air right now."),
    (r"already streaming on another device|concurrent stream",
     "FastChannels says too many streams run on this account."),
    (r"stream is DRM-protected|proprietary DRM", "FastChannels cannot play this stream's DRM protection."),
    (r"\b(?:channel|broadcast|game) not found|channel not playable", _GONE),
)
_ANY = _table(
    (r"contentGeoRestricted|account is registered to ZIP|outside the home location|is US-only",
     "FastChannels says the source blocks this in your region."),
    (r"not entitled|not in subscription|denied playback entitlement|(?:doesn.t|does not) include|has no access|"
     r"this channel isn.t available to this account|no active pass|no playable membership|needs an ESPN\+ account|"
     r"not a participating provider|no subscription|subscription found",
     "FastChannels says your account or plan does not include this."),
    (r"rate.limit(?:ing|ed)", "FastChannels has asked the source too often and has to wait a while."),
    (r"not signed in|\bsign in (?:on|with|again|to|from)\b|not authenticated|\bauth failed|[\]\u2014] no session\b|"
     r"(?:session|token|sign-in)(?: has)? expired|credentials are not configured|a username and password|"
     r"(?:username|email) and password (?:are|in)\b",
     "FastChannels is not signed in to the source, or its sign-in has expired."),
    (r"(?:HTTP(?: Error| status)?|status(?: code)?|answered) ?[=:]? ?([45][0-9]{2})\b|failed \(([45][0-9]{2})\)|"
     r"returned ([45][0-9]{2}) (?:for|or)\b|\b([45][0-9]{2}) (?:Client|Server) Error",
     "FastChannels got HTTP {} from the source."),
    (r"timed out(?! waiting)|(?:Read|Connect)Timeout|Max retries exceeded|(?:NewConnection|NameResolution)Error|"
     r"Connection(?:Reset)?Error|Connection (?:refused|reset|aborted)|Network unavailable|"
     r"could not (?:reach|resolve host)|failed to connect to",
     "FastChannels could not reach the source, or got no answer in time."),
)
# What FC says of the failure itself, for when its detail fits no row.
_WHAT = {
    "unknown channel": "FastChannels does not have this channel any more.",
    "channel confirmed dead": _GONE,
    "is Widevine and no bridge is set up": _NO_DRM,
    "channel not authorized": "FastChannels says your account may not play this right now.",
    "TVE authorization unavailable": "FastChannels could not confirm your TV provider sign-in.",
}
UNPLAYED = "FastChannels could not play it; its log says why."
UNREAD = "FastChannels reported a problem with the last update of this source."


def _cause(text, table):
    text = re.split(r"[{<]", text[:1000], maxsplit=1)[0]   # an answer's body is not FC's own words
    for pattern, sentence in table:
        match = pattern.search(text)
        if match:
            return sentence.format(match[match.lastindex or 0])   # only the HTTP row has a place for it, and groups
    return ""


def source_error(text):
    """The sentence for a source's last_error, or "" without one."""
    return (_cause(text, _ANY) or UNREAD) if isinstance(text, str) and text.strip() else ""


_LINE = re.compile(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d,\d{3} ([A-Z]+) +app\.routes\.\S+: (.*)")
_PROXY = re.compile(r"\[([\w -]+)\] (.*)")


def _source_of(tag):
    """The source in a proxy's tag: "samsung-proxy", "free_networks proxy", "warner-tve"."""
    return re.sub(r"[ -]proxy$", "", tag).replace("-", "_")


def reason(lines, source, channel_id):
    """Why FC could not play the channel (its source's name and its id there), from FC's log lines, or "".

    Only a warning or error that names this channel of this source and stands after the newest request to play it, and
    is not an older request's by its id: no clocks are compared, and an older reason is over. A line that names only
    the source can be about another of its channels, so it does not count, nor does a line from outside the play routes
    (a guide or channel check), nor one about a single segment or key, which FC recovers from. A message's further
    lines (a traceback, a body) are never read."""
    if not source or not channel_id or not isinstance(lines, list):
        return ""
    here = "%s/%s" % (re.escape(source), re.escape(channel_id))
    named = "source=%s channel_id=%s" % (re.escape(source), re.escape(channel_id))
    request = re.compile(r"\[play\] (?:request_id=(\S+) ip=\S+|request ip=\S+) %s channel_name=(.*)" % named)
    unknown = re.compile(r"\[play\] request ip=\S+ unknown channel " + here)
    failed = re.compile(r"\[play\] ([A-Za-z ]+?) (?:request_id=(\S+) )?(?:ip=\S+ )?%s(?: channel_name=(.*)|: (.*))"
                        % named)
    bridge = re.compile(r"\[play\] %s (is Widevine and no bridge is set up)" % here)
    # Most proxies cut an id to 40 characters, so one that long can be the start of another channel's.
    proxied = re.compile(r"((?:[\w-]+ )+)for %s(?:: (.*)|( answered HTTP [0-9]+).*)?" % re.escape(channel_id))
    found, names = None, ()   # (what failed, the detail)
    newest, older = None, set()   # request ids; some lines have none, or "-"
    for line in lines:
        match = _LINE.match(line) if isinstance(line, str) else None
        if not match:
            continue
        level, message = match[1], match[2].rstrip()
        asked = request.fullmatch(message)
        if asked:   # the channel's name, and most often the numbers it has in FC's playlists ("; main #12, Kids #3")
            older.add(newest)
            newest, name = asked[1], asked[2][:1000]
            older -= {newest, None, "-"}
            found, names = None, (name, re.sub(r"; [^;]*#[^;]*$", "", name))
            continue
        if unknown.fullmatch(message):
            found, names = ("unknown channel", ""), ()
            continue
        if not names or level not in ("WARNING", "ERROR", "CRITICAL"):
            continue
        own = failed.fullmatch(message)
        if own:
            if own[2] in older:   # it ended late
                continue
            detail = own[4] or ""
            if own[3] is not None:   # "<name>: <detail>", and a name can hold ": " too
                detail = next((own[3][len(name) + 2:] for name in names if own[3].startswith(name + ": ")), "")
            found = own[1], detail
            continue
        own = bridge.fullmatch(message)
        if own:
            found = own[1], ""
            continue
        tagged = _PROXY.fullmatch(message) if len(channel_id) < 40 else None
        if not tagged:
            continue
        tag, text = tagged[1], tagged[2]
        if tag == "browser-proxy" and text.startswith(source + " "):
            tag, text = source, text[len(source) + 1:]
        match = proxied.fullmatch(text) if _source_of(tag) == _source_of(source) else None
        if match and not re.search(r"\b(?:segment|key)\b", match[1]):
            found = match[1].strip(), match[2] or match[3] or ""
    if not found:
        return ""
    what, detail = found
    # A title or an id can hold the words of a row. An id of digits cannot, but can be the status.
    for own in filter(None, (*names, "" if channel_id.isdigit() else channel_id)):
        detail = re.sub(r"(?<!\w)%s(?!\w)" % re.escape(own), "", detail)
    return _cause(detail, _STREAM + _ANY) or _WHAT.get(what) or UNPLAYED
