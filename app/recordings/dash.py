"""DASH manifests of protected channels, given as the tracks and segments app.recordings.hls gives of a playlist, so a
recording is made and played the same way. The key lines are those HLS has for Widevine. Nothing here reads or writes
anything, and no segment is decrypted."""
import base64
import bisect
import functools
import math
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import urljoin

from app import adbreaks

WIDEVINE = "urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed"
MP4 = "urn:mpeg:dash:mp4protection:2011"
METHODS = {"cenc": "SAMPLE-AES-CTR", "cbcs": "SAMPLE-AES"}
WINDOW = 30             # segments listed of a source that states only their length, newest last
EDGE = 0.1              # seconds: sound and pictures do not end at quite the same time
MOST = 20000            # segments of one track in one manifest: more is no live window
SCAN = 1 << 20          # an init segment is a few KB

_DURATION = re.compile(r"P(?:0+Y)?(?:0+M)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?")
_FIELD = re.compile(r"\$(?:(RepresentationID|Number|Bandwidth|Time)(?:%0(\d{1,2})([dxX]))?)?\$")


def _careful(read):
    """A manifest with a value that makes no sense (a time scale of 0, a segment without a length) is a ValueError."""
    @functools.wraps(read)
    def wrapped(*args):
        try:
            return read(*args)
        except (ArithmeticError, TypeError, LookupError):
            raise ValueError("a manifest that cannot be read") from None
    return wrapped


def local_name(element):
    return element.tag.rpartition("}")[2]


def _all(element, name):
    return [child for child in element if local_name(child) == name]


def _seconds(text):
    """An xs:duration in seconds, None for none."""
    if text is None:
        return None
    found = _DURATION.fullmatch(text.strip())
    if not found:
        raise ValueError("a duration that cannot be read")
    days, hours, minutes, seconds = (float(part or 0) for part in found.groups())
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def timestamp(text):
    """An xs:dateTime as a unix time. Without a zone it is UTC."""
    text = text.strip()
    at = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text)
    return (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp()


def _root(text):
    try:
        root = ET.fromstring(text)
    except (ET.ParseError, LookupError):
        raise ValueError("not a manifest") from None
    if local_name(root) != "MPD":
        raise ValueError("not a manifest")
    return root


def history(body):
    """Seconds of DASH history. None means unknown, zero means no rolling window."""
    try:
        root = body if isinstance(body, ET.Element) else _root(body)
        if local_name(root) == "MPD":
            if root.get("type", "static") == "static":
                return 0
            duration = root.get("timeShiftBufferDepth", "").strip()
            if root.get("type") == "dynamic" and duration not in ("", "P", "PT"):
                return _seconds(duration)
    except (ET.ParseError, LookupError, ValueError):
        pass
    return None


def location(text, base):
    """Where the manifest says it is to be read from next, "" when it does not."""
    found = _all(_root(text), "Location")
    return urljoin(base, (found[0].text or "").strip()) if found else ""


def _base(element, base):
    """The first of several: the others are the same files on another network."""
    found = _all(element, "BaseURL")
    return urljoin(base, (found[0].text or "").strip()) if found else base


class _Rep:
    """One Representation with what it inherits."""

    def __init__(self, period, group, element, base):
        def get(name, default=""):
            return element.get(name) or group.get(name) or default
        self.period, self.id = period, element.get("id") or ""
        self.kind = (group.get("contentType") or get("mimeType")).partition("/")[0]
        self.codecs, self.lang = get("codecs"), group.get("lang") or ""
        self.bandwidth = int(get("bandwidth", "0"))
        self.width, self.height = int(get("width", "0")), int(get("height", "0"))
        self.rate = get("frameRate")
        self.label = next((label.text.strip() for label in _all(group, "Label") if label.text), "")
        self.base = _base(element, _base(group, _base(period.element, base)))
        self.levels = (period.element, group, element)
        self.key = _key(_all(group, "ContentProtection") + _all(element, "ContentProtection"))

    @property
    def family(self):
        return self.codecs.partition(".")[0]


class _Period:
    def __init__(self, element, start, end):
        self.element, self.start, self.end = element, start, end


def _periods(root):
    out, after = [], 0.0
    for element in _all(root, "Period"):
        start = _seconds(element.get("start"))
        start = after if start is None else start
        length = _seconds(element.get("duration"))
        if out and out[-1].end is None:
            out[-1].end = start
        out.append(_Period(element, start, None if length is None else start + length))
        after = start + (length or 0.0)
    return out


def _reps(period, base):
    out = []
    for group in _all(period.element, "AdaptationSet"):
        if any("trickmode" in (prop.get("schemeIdUri") or "")
               for prop in _all(group, "EssentialProperty") + _all(group, "SupplementalProperty")):
            continue
        out += [_Rep(period, group, element, base) for element in _all(group, "Representation")]
    return [rep for rep in out if rep.kind in ("video", "audio")]


def _key(protections):
    """The key line HLS has for this protection, "" for clear segments. Without a Widevine system it names none, so
    nothing plays it; without that system's data its URI is empty, and with_pssh() fills it in."""
    if not protections:
        return ""
    method, kid, pssh, widevine = "cenc", "", "", False
    for protection in protections:
        scheme = (protection.get("schemeIdUri") or "").lower()
        if scheme == MP4:
            method = (protection.get("value") or method).lower()
            kid = next((value for name, value in protection.attrib.items() if name.endswith("default_KID")), kid)
        elif scheme == WIDEVINE:
            widevine = True
            pssh = next((re.sub(r"\s", "", data.text or "") for data in _all(protection, "pssh")), pssh)
    if method not in METHODS:
        raise ValueError("an encryption coax does not know")
    line = "#EXT-X-KEY:METHOD=" + METHODS[method]
    if not widevine:
        return line
    if not re.fullmatch(r"[A-Za-z0-9+/=]*", pssh):   # it goes into a playlist
        raise ValueError("key data that cannot be read")
    kid = kid.replace("-", "")
    return line + ',URI="%s"%s,KEYFORMAT="%s",KEYFORMATVERSIONS="1"' % (
        pssh and "data:text/plain;base64," + pssh, ",KEYID=0x" + kid if re.fullmatch("[0-9a-fA-F]{32}", kid) else "",
        WIDEVINE)


def lacks_data(keys):
    return any('URI=""' in line for line in keys)


def with_pssh(keys, init):
    """The key lines, with the Widevine data of the init segment where the manifest gave none."""
    if not lacks_data(keys):
        return keys
    at, system = init.find(b"pssh", 0, SCAN), bytes.fromhex(WIDEVINE.rpartition(":")[2].replace("-", ""))
    while at >= 4:
        size = int.from_bytes(init[at - 4:at], "big")
        if init[at + 8:at + 24] == system and 32 <= size <= len(init) - at + 4:
            data = base64.b64encode(init[at - 4:at - 4 + size]).decode()
            return tuple(line.replace('URI=""', 'URI="data:text/plain;base64,%s"' % data) for line in keys)
        at = init.find(b"pssh", at + 4, SCAN)
    raise ValueError("no Widevine data for the key")


def _number(text):
    """"60000/1001" as a number."""
    top, _, under = text.partition("/")
    return float(top) / float(under or 1)


@_careful
def tracks(text, base):
    """The quality levels and one sound track per language, of the newest protected period: an ad break has levels of
    its own. "url" says which one it is, for playlist()."""
    root = _root(text)
    for period in reversed(_periods(root)):
        reps = _reps(period, _base(root, base))
        if any(rep.key and rep.kind == "video" for rep in reps):
            break
    else:
        return []
    # shortcut: one codec for sound, AAC where there is any, else no browser plays it; Dolby needs a second group.
    sounds = [rep for rep in reps if rep.kind == "audio"]
    codec = next((rep.family for rep in sounds if rep.family == "mp4a"), sounds[0].family if sounds else "")
    chosen = {}
    for rep in sounds:
        if rep.family == codec and rep.bandwidth > getattr(chosen.get((rep.lang, rep.label)), "bandwidth", -1):
            chosen[(rep.lang, rep.label)] = rep
    out = []
    for n, rep in enumerate(chosen.values()):
        clean = [re.sub(r'["\r\n]', "", text) for text in (rep.label or rep.lang or "Main", rep.lang)]
        line = '#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="audio",NAME="%s",DEFAULT=%s,AUTOSELECT=YES%s' % (
            "%s %d" % (clean[0], n + 1) if n else clean[0], "NO" if n else "YES", clean[1] and ',LANGUAGE="%s"' % clean[1])
        out.append((rep, "audio", line))
    sound = next(iter(chosen.values()), None)
    for rep in reps:
        if rep.kind != "video":
            continue
        codecs = re.sub(r'["\r\n]', "", ",".join(filter(None, (rep.codecs, sound and sound.codecs))))
        line = "#EXT-X-STREAM-INF:BANDWIDTH=%d" % (rep.bandwidth + (sound.bandwidth if sound else 0) or 1)
        line += codecs and ',CODECS="%s"' % codecs
        line += ",RESOLUTION=%dx%d" % (rep.width, rep.height) if rep.width and rep.height else ""
        line += ",FRAME-RATE=%.3f" % _number(rep.rate) if rep.rate else ""
        out.append((rep, "video", line + (',AUDIO="audio"' if sound else "")))
    count, listed = {"video": 0, "audio": 0}, []
    for rep, kind, line in out:
        listed.append({"id": "%s%d" % (kind[0], count[kind]), "kind": kind, "line": line, "url": " ".join(
            (kind, rep.lang or "-", rep.family or "-", str(rep.height), str(rep.bandwidth), rep.id))})
        count[kind] += 1
    return listed


def _same(reps, wanted):
    """The track in another period: that quality level, or the nearest one an ad break has."""
    kind, lang, family, height, bandwidth, rep_id = wanted.split(" ", 5)
    return min((rep for rep in reps if rep.kind == kind), default=None, key=lambda rep: (
        (rep.lang or "-") != lang, (rep.family or "-") != family, abs(rep.height - int(height)),
        abs(rep.bandwidth - int(bandwidth)), rep.id != rep_id))


def _fill(template, rep, number=0, time=0):
    values = {"RepresentationID": rep.id, "Number": number, "Bandwidth": rep.bandwidth, "Time": time}

    def one(found):
        name, width, form = found.groups()
        if name is None:
            return "$"
        return str(values[name]) if width is None else "%0*{}".format(form) % (int(width), int(values[name]))
    return urljoin(rep.base, _FIELD.sub(one, template))


def _times(rep, stated, timeline, now, start, depth):
    """[(number, time, duration)] of the segments of one track in one period, in the track's own time scale. depth: the
    seconds the source keeps a segment, None when it does not say."""
    scale, first = int(stated.get("timescale", "1")), int(stated.get("startNumber", "1"))
    shift = int(stated.get("presentationTimeOffset", "0"))
    if timeline is not None:
        out, at = [], 0
        for entry in _all(timeline, "S"):
            at, length, more = int(entry.get("t", at)), int(entry.get("d")), int(entry.get("r", "0"))
            if more < 0 or length <= 0 or len(out) + more >= MOST:
                raise ValueError("a segment timeline coax does not know")
            out += [(first + len(out) + i, at + i * length, length) for i in range(more + 1)]
            at += (more + 1) * length
        return out
    length = int(stated["duration"]) if "duration" in stated else 0
    if length <= 0:
        raise ValueError("segments without a length")
    end = math.inf if rep.period.end is None else start - rep.period.start + rep.period.end
    total = (min(now, end) - start) * scale
    count = math.ceil(total / length) if end <= now else math.floor(total / length)     # only those that are over
    oldest = 0 if depth is None else math.ceil((now - depth - start) * scale / length)  # what is gone is not asked for
    return [(first + i, shift + i * length, min(length, total - i * length))
            for i in range(max(0, count - WINDOW, oldest if end <= now else min(oldest, count - 1)), count)]


def _events(periods, began):
    """EventStream has its own offset and timescale, independent of SegmentTemplate."""
    events = []
    try:
        for period in periods:
            for stream in _all(period.element, "EventStream"):
                if not stream.get("schemeIdUri", "").lower().startswith("urn:scte:scte35:"):
                    continue
                scale = int(stream.get("timescale", "1"))
                offset = int(stream.get("presentationTimeOffset", "0"))
                if scale <= 0:
                    return []
                for event in _all(stream, "Event"):
                    if len(events) >= 256:
                        return []
                    start = period.start + (int(event.get("presentationTime", "0")) - offset) / scale
                    data = event.get("messageData") or (ET.tostring(event, encoding="unicode") if len(event) else event.text)
                    events.append({"start": began + start, "duration": int(event.get("duration", "0")) / scale,
                                   "data": data, "id": event.get("id")})
        return adbreaks.dash_events(events)
    except (ValueError, ArithmeticError, RecursionError, LookupError, TypeError):
        return []   # malformed optional metadata cannot interrupt the recording


@_careful
def playlist(text, base, wanted, now, events=None):
    """(target duration, segments) of a track named by tracks(), as hls.segments() gives them, each with "at": when it
    starts, a unix time, and "zero": when the source's own clock was 0, which changes where that starts over. ValueError for a form coax cannot record."""
    root = _root(text)
    if root.get("type") != "dynamic" or not root.get("availabilityStartTime"):
        raise ValueError("not a live manifest")
    began, out, depth = timestamp(root.get("availabilityStartTime")), [], _seconds(root.get("timeShiftBufferDepth"))
    periods = _periods(root)
    cues = _events(periods, began) if wanted.startswith("video ") else []
    if events is not None:
        # A recorder can hear a correction even when there is no new segment.
        events.extend(cues)
    breaks = adbreaks.dash_ranges(cues, tolerance=0) if events is None else []
    for period in periods:
        rep = _same(_reps(period, _base(root, base)), wanted)
        if rep is None:
            continue
        stated, timeline = {}, None
        for level in rep.levels:
            if _all(level, "SegmentList") or _all(level, "SegmentBase"):
                raise ValueError("a segment list is not supported")
            for template in _all(level, "SegmentTemplate"):
                stated.update(template.attrib)
                timeline = next(iter(_all(template, "SegmentTimeline")), timeline)
        if not stated.get("media"):
            raise ValueError("segments without an address")
        scale, shift = int(stated.get("timescale", "1")), int(stated.get("presentationTimeOffset", "0"))
        init = _fill(stated["initialization"], rep) if stated.get("initialization") else ""
        keys, turn = (rep.key,) if rep.key else (), True
        zero = began + period.start - shift / scale
        for number, time, length in _times(rep, stated, timeline, now, began + period.start, depth):
            if period.end is not None and period.start + (time - shift) / scale > period.end - EDGE:
                break       # some sources go on listing: the next period has it too
            at = zero + time / scale
            if out and at < out[-1]["at"] + min(length / scale, out[-1]["duration"]) / 2:
                continue    # a break inside a segment: both periods list it
            hole = bool(out) and at > out[-1]["at"] + out[-1]["duration"] + length / scale / 2
            out.append({"url": _fill(stated["media"], rep, number, time), "duration": length / scale, "keys": keys,
                        "map": init, "discontinuity": turn and bool(out) or hole, "at": at, "zero": zero})
            if breaks:
                spans = [[max(0, start - at), min(length / scale, end - at)] for start, end in breaks
                         if start < at + length / scale and end > at]
                if spans:
                    out[-1]["ads"] = spans
            turn = False
        if len(out) > MOST:
            raise ValueError("a segment timeline coax does not know")
    if events is None and cues and out:
        out[0]["mpd"] = cues
    return max((math.ceil(segment["duration"]) for segment in out), default=0), out


def first_number(segments, known):
    """The number of the first segment. DASH counts anew in every period or not at all, so coax counts itself, by when a
    segment starts. known: [(number, "at", duration)] of the segments last listed, oldest first."""
    if not known or not segments:
        return 0
    starts = [at for _number, at, _duration in known]
    for i in range(len(segments) - 1, -1, -1):
        at = segments[i]["at"]
        after = bisect.bisect(starts, at)
        for number, start, duration in known[max(0, after - 1):after + 1]:
            if abs(start - at) < min(duration, segments[i]["duration"]) / 2:    # a break can cut a segment very short
                return number - i
    number, at, duration = known[-1]
    if segments[-1]["at"] < at:     # an old manifest from a cache: nothing in it is new
        return number - len(segments) + 1
    return number + (1 if abs(segments[0]["at"] - at - duration) < duration / 2 else 2)     # 2: some are lost between
