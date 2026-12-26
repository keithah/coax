"""HLS playlists of protected channels: what a source playlist lists, and coax's own playlist for one key system.
Nothing here reads or writes anything, and no segment is decrypted."""
import math
import re
from urllib.parse import urljoin

FAIRPLAY = "fairplay"
WIDEVINE = "widevine"
KEYFORMATS = {"com.apple.streamingkeydelivery": FAIRPLAY,
              "urn:uuid:edef8ba9-79d6-4ace-a3c8-27dcd51d21ed": WIDEVINE}

_ATTR = re.compile(r'([A-Z0-9-]+)=("[^"]*"|[^,]*)')
_NO_KEY = "#EXT-X-KEY:METHOD=NONE"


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
    """The segments of a media playlist, each with the key lines and init segment in force for it."""
    found, keys, used, init, duration, discontinuity = [], [], False, "", None, False
    for line in _lines(media_text):
        if line.startswith("#EXT-X-KEY:"):
            if used:
                keys, used = [], False
            keys.append(line)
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
        elif not line.startswith("#") and duration is not None:
            found.append({"url": urljoin(base, line), "duration": duration, "keys": tuple(keys), "map": init,
                          "discontinuity": discontinuity})
            used, duration, discontinuity = True, None, False
    return found


def _system(line: str):
    return KEYFORMATS.get(_attrs(line).get("KEYFORMAT"))


def systems(keys: tuple, fmp4: bool) -> set:
    """The key systems that can play segments under these key lines."""
    found = {_system(line) for line in keys} - {None}
    # Widevine cannot play MPEG-TS SAMPLE-AES.
    return found if fmp4 else found - {WIDEVINE}


def protected(keys: tuple) -> bool:
    return any(_attrs(line).get("METHOD") != "NONE" for line in keys)


def on_every_device(keys: tuple, fmp4: bool) -> bool:
    """Whether segments under these key lines are clear, or play with FairPlay and with Widevine."""
    return not protected(keys) or systems(keys, fmp4) >= {FAIRPLAY, WIDEVINE}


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


def media(rows: list, system: str, ended: bool, address) -> str:
    out = ["#EXTM3U", "#EXT-X-VERSION:6",
           "#EXT-X-TARGETDURATION:%d" % max((math.ceil(row["duration"]) for row in rows), default=1),
           "#EXT-X-MEDIA-SEQUENCE:0", "#EXT-X-PLAYLIST-TYPE:EVENT"]
    keys, init = [], ""
    for row in rows:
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
        out += ["#EXTINF:%.3f," % row["duration"], address(row["file"])]
    if ended:
        out.append("#EXT-X-ENDLIST")
    return "\n".join(out) + "\n"
