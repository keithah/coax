"""HLS playlists of protected channels: what a source playlist lists, and coax's own playlist for one key system.
Nothing here reads or writes anything, and no segment is decrypted."""
import contextlib
import math
import re
from datetime import datetime, timezone
from urllib.parse import urljoin

from app.recordings import emsg

FAIRPLAY = "fairplay"
WIDEVINE = "widevine"
KEYFORMATS = {"com.apple.streamingkeydelivery": FAIRPLAY,
              "urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed": WIDEVINE}

_ATTR = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')
_NO_KEY = "#EXT-X-KEY:METHOD=NONE"
_TIME = "#EXT-X-PROGRAM-DATE-TIME:"
HOLE = 0.5      # seconds without a segment that are more than a break where sound or picture ends early
SETTLED = 20    # seconds of segments after a hole until the other tracks are taken to have got past it too


def _attrs(line: str) -> dict:
    return {name: value.strip('"') for name, value in _ATTR.findall(line.partition(":")[2])}


def _lines(text: str) -> list:
    return [line.strip() for line in text.splitlines() if line.strip()]


def tracks(master_text: str, base: str) -> list:
    """The video variants and audio renditions of a master playlist. A media playlist is its own one video track."""
    found, count, variant = [], {"video": 0, "audio": 0}, None

    def add(kind, line, url):
        found.append({"id": "%s%d" % (kind[0], count[kind]), "kind": kind, "line": line,
                      "url": urljoin(base, url) if url else ""})
        count[kind] += 1

    lines = _lines(master_text)
    for line in lines:
        if line.startswith("#EXT-X-STREAM-INF:"):
            variant = line
        elif line.startswith("#EXT-X-MEDIA:"):
            attrs = _attrs(line)
            if attrs.get("TYPE") == "AUDIO":
                # No URI means the sound is inside the video segments; the group still has to be defined.
                add("audio", re.sub(r',URI="[^"]*"|URI="[^"]*",', "", line), attrs.get("URI", ""))
        elif variant and not line.startswith("#"):
            add("video", variant, line)
            variant = None
    if not found and any(line.startswith("#EXTINF:") for line in lines):
        add("video", "", base)
    return found


def segments(media_text: str, base: str) -> list:
    """The segments of a media playlist, each with the key lines and init segment in force for it, and "at", when it
    starts, once the source has said so."""
    found, keys, init, duration, discontinuity, at = [], {}, "", None, False, None
    for line in _lines(media_text):
        if line.startswith("#EXT-X-KEY:"):
            # A key line replaces only the one of its own KEYFORMAT; METHOD=NONE ends them all. So does a change
            # between whole-segment AES-128 and the rest, which cannot be one key for one segment.
            attrs = _attrs(line)
            aes = attrs.get("METHOD") == "AES-128"
            if attrs.get("METHOD") == "NONE" or None in keys or any(
                    (_attrs(held).get("METHOD") == "AES-128") != aes for held in keys.values()):
                keys = {}
            keys[None if attrs.get("METHOD") == "NONE" else attrs.get("KEYFORMAT", "identity")] = line
        elif line.startswith("#EXT-X-BYTERANGE:") or (line.startswith("#EXT-X-MAP:") and "BYTERANGE" in _attrs(line)):
            # Reading the whole file for each range would record the wrong bytes.
            raise ValueError("byte-range playlists are not supported")
        elif line.startswith("#EXT-X-MAP:"):
            uri = _attrs(line).get("URI")
            if not uri:
                raise ValueError("EXT-X-MAP has no URI")
            init = urljoin(base, uri)
        elif line.startswith("#EXTINF:"):
            duration = float(line[len("#EXTINF:"):].split(",")[0])
        elif line == "#EXT-X-DISCONTINUITY":
            discontinuity = True
        elif line.startswith(_TIME):
            with contextlib.suppress(ValueError, OverflowError):   # one that cannot be read is as good as none
                time = datetime.fromisoformat(line[len(_TIME):].strip())
                at = (time if time.tzinfo else time.replace(tzinfo=timezone.utc)).timestamp()
        elif not line.startswith("#") and duration is not None:
            found.append({"url": urljoin(base, line), "duration": duration, "keys": tuple(keys.values()), "map": init,
                          "discontinuity": discontinuity, **({} if at is None else {"at": at})})
            at = None if at is None else at + duration
            duration, discontinuity = None, False
    return found


def _system(line: str):
    return KEYFORMATS.get(_attrs(line).get("KEYFORMAT"))


def single_fairplay_uri(tracks):
    """The recorded SKD URI for a client that omits it. Never guess across key rotations."""
    uri = ""
    for rows in tracks:
        for row in rows:
            for line in row.get("keys", ()):
                if _system(line) != FAIRPLAY:
                    continue
                current = _attrs(line).get("URI", "")
                if not current or (uri and current != uri):
                    return ""
                uri = current
    return uri


def systems(keys: tuple, fmp4: bool) -> set:
    """The key systems that can play segments under these key lines."""
    found = {_system(line) for line in keys} - {None}
    # Widevine cannot play MPEG-TS SAMPLE-AES.
    return found if fmp4 else found - {WIDEVINE}


def protected(keys: tuple) -> bool:
    return any(_attrs(line).get("METHOD") != "NONE" for line in keys)


# What a recording is a copy for -> the key systems every protected segment of it plays with.
COPIES = {"shared": {FAIRPLAY, WIDEVINE}, FAIRPLAY: {FAIRPLAY}, WIDEVINE: {WIDEVINE}}


def plays(keys: tuple, fmp4: bool, copy: str) -> bool:
    """Whether segments under these key lines are clear, or play with every key system of this copy."""
    return not protected(keys) or systems(keys, fmp4) >= COPIES[copy]


def key_ids(init: bytes) -> list:
    """The default key id of an fMP4 init segment, from its tenc box."""
    at = init.find(b"tenc")
    kid = init[at + 12:at + 28]
    return [kid.hex()] if at >= 0 and len(kid) == 16 else []


def _without_groups(line: str) -> str:
    """A variant line without the subtitle and caption groups, which coax's master does not carry."""
    head, _, attrs = line.partition(":")
    return head + ":" + ",".join("%s=%s" % (name, value) for name, value in _ATTR.findall(attrs)
                                 if name not in ("SUBTITLES", "CLOSED-CAPTIONS") or not value.startswith('"'))


def master(track_rows: list, address) -> str:
    out = ["#EXTM3U", "#EXT-X-VERSION:6"]
    for track in track_rows:
        url = address(track["id"] + ".m3u8")
        if track.get("url") == "":
            out.append(track["line"])
        elif track["kind"] == "audio":
            out.append('%s,URI="%s"' % (track["line"], url))
        else:
            # A source with no master has no line, and a master needs one.
            out += [_without_groups(track["line"] or "#EXT-X-STREAM-INF:BANDWIDTH=1"), url]
    return "\n".join(out) + "\n"


def target(media_text: str) -> int:
    """A media playlist's EXT-X-TARGETDURATION, 0 when it states none."""
    found = re.search(r"^#EXT-X-TARGETDURATION:\s*(\d+)", media_text, re.MULTILINE)
    return int(found.group(1)) if found else 0


def _lengths(rows: list, ended: bool, target: int, others) -> list:
    """[(seconds missing before it, its length)] of every segment that can be listed. A player puts what follows a
    discontinuity where the lengths before it add up to, on each track alone, so both are by when segments start: sound and
    picture do not end a period at the same time, and one can miss a segment. What every track misses is left out, nobody
    has to sit through it. others(): the rows of every other track, asked for only when something is missing.
    None of this may change while a player reloads the playlist, so what is not certain yet is not listed."""
    found, beside = [[0.0, row["duration"]] for row in rows], None      # beside: when the segments of the others are
    for i, (row, after) in enumerate(zip(rows, rows[1:])):
        if not after["discontinuity"] or "at" not in row or "at" not in after:
            continue
        end, room = row["at"] + row["duration"], after["at"] - row["at"]
        if 0 < room < row["duration"] + HOLE:
            found[i][1] = min(room, max(target, int(row["duration"] + 0.5)) + 0.499)
            found[i + 1][0] = room - found[i][1]
        elif room > 0:
            if beside is None:
                tracks = [[(other["at"], other["at"] + other["duration"]) for other in track if "at" in other] for track in others()]
                beside = sorted(span for track in tracks for span in track)
                reached = min((track[-1][1] if track else 0 for track in tracks), default=math.inf)     # by all of them
            for start, stop in beside:
                start, stop = max(start, end), min(stop, after["at"])
                if stop > start:
                    found[i + 1][0], end = found[i + 1][0] + stop - start, stop
            # shortcut: a track further behind than SETTLED can still change a gap, wait for all if one ever does.
            if not ended and reached < after["at"] and found[i + 1][0] < room - row["duration"] - 0.001 \
                    and rows[-1].get("at", math.inf) - after["at"] < SETTLED:
                return found[:i + 1]
    return found if ended or "at" not in rows[-1] else found[:-1]   # how long the newest is shows with the next one


def _timeline(rows, ended, target, others):
    """Match the EXTINF clock exactly, including rounding and synthetic gaps."""
    longest = target or max([1] + [int(row["duration"] + 0.5) for row in rows])
    # Old DASH rows have anonymous intervals. They cannot overrule a decoded cancellation or early return.
    decoded = any(row.get("mpd") or row.get("emsg") for row in rows)
    projected = emsg.ranges(rows) if decoded else {}
    position, video_end, spans = 0.0, 0.0, []
    for row, (missing, length) in zip(rows, _lengths(rows, ended, longest, others)):
        while missing > 0.001:
            part = min(missing, longest)
            position += round(part, 3)
            missing -= part
        ranges = projected.get(row.get("file"), []) if decoded else row.get("ads", [])
        for start, end in sorted(ranges):
            start = round(position + max(0, start), 3)
            end = round(position + min(length, row["duration"], end), 3)
            if start >= end:
                continue
            if spans and start <= spans[-1][1]:
                spans[-1][1] = max(end, spans[-1][1])
            else:
                spans.append([start, end])
        # A duration stretched over a discontinuity adds no saved picture.
        video_end = round(position + min(length, row["duration"]), 3)
        position += round(length, 3)
    return spans, video_end


def ads(rec, read):
    """A player can change variants at any time. Offer only what every saved variant agrees on."""
    tracks = [t for t in rec["tracks"] if t.get("url") != ""]
    saved = {}

    def rows(track):
        key = track["id"]
        if key not in saved:
            saved[key] = read(key)
        return saved[key]

    ended = rec["state"] != "recording"
    edge = math.inf
    common = None
    for track in tracks:
        if track["kind"] != "video" or not rows(track):
            continue
        spans, video_end = _timeline(rows(track), ended, track.get("target"),
                                     lambda: [rows(t) for t in tracks if t != track])
        edge = min(edge, video_end)
        if common is None:
            common = spans
        else:
            overlap, i = [], 0
            for start, end in spans:
                while i < len(common) and common[i][1] <= start:
                    i += 1
                while i < len(common) and common[i][0] < end:
                    left, right = common[i]
                    overlap.append([max(start, left), min(end, right)])
                    if right > end:
                        break
                    i += 1
            common = overlap
        if not common:
            return []
    # A growing break can move with the shortest variant on every refresh.
    return [{"start": start, "end": end, "by": "source", "skip": ended or end < edge}
            for start, end in common or []]


def media(rows: list, system: str, ended: bool, address, target: int = 0, others=list) -> str:
    # target is the source's own, which may not change either.
    longest = max([target or 1] + [int(row["duration"] + 0.5) for row in rows])
    lengths = _lengths(rows, ended, target or longest, others) if rows else []
    out = ["#EXTM3U", "#EXT-X-VERSION:6",
           "#EXT-X-TARGETDURATION:%d" % longest,
           "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:EVENT"]
    if lengths and "at" in rows[0]:   # tracks can start a segment apart, and players line them up by this
        out.append(_TIME + datetime.fromtimestamp(rows[0]["at"], timezone.utc).isoformat(timespec="milliseconds"))
    keys, init, file = [], "", ""
    for row, (missing, length) in zip(rows, lengths):
        while missing > 0.001:      # a player that does not know the tag gets the segment before again
            part = min(missing, target or longest)
            out += ["#EXT-X-GAP", "#EXTINF:%.3f," % part, address(file)]
            missing -= part
        file = row["file"]
        if row["discontinuity"]:
            out.append("#EXT-X-DISCONTINUITY")
        wanted = [line for line in row["keys"] if _system(line) == system]
        if not wanted and protected(row["keys"]):
            raise ValueError("part of this recording has no %s key" % system)
        if wanted != keys:
            # Clear segments after protected ones must say so, or the last key stays in force.
            out += wanted or [_NO_KEY]
            keys = wanted
        if row["map"] and row["map"] != init:
            init = row["map"]
            out.append('#EXT-X-MAP:URI="%s"' % address(init))
        out += ["#EXTINF:%.3f," % length, address(file)]
    if ended:
        out.append("#EXT-X-ENDLIST")
    return "\n".join(out) + "\n"
