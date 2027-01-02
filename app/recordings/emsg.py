"""DASH in-band SCTE 35 events. Read only top-level box headers and small event payloads."""
import base64
import bisect
import io
import json
import struct
import xml.etree.ElementTree as ET

from app import adbreaks


def _event(data, row):
    version = data[0]
    if data[1:4] != b"\0\0\0":
        return
    if version == 0:
        scheme, _, rest = data[4:].split(b"\0", 2)
        scale, delta, duration, ident = struct.unpack(">4I", rest[:16])
        start = row["at"] + delta / scale
        payload = rest[16:]
    elif version == 1:
        scale, time, duration, ident = struct.unpack(">IQII", data[4:24])
        scheme, _, payload = data[24:].split(b"\0", 2)
        start = row["zero"] + time / scale
    else:
        return
    if not scheme.lower().startswith(b"urn:scte:scte35:") or abs(start - row["at"]) > adbreaks.admarks.LONGEST:
        return
    message = base64.b64encode(payload).decode() if payload.startswith(b"\xfc") else payload.decode("utf-8")
    decoded = adbreaks.dash_events([{"start": start, "duration": 0 if duration == 0xffffffff else duration / scale,
                                    "id": ident, "data": message}])
    if decoded:
        return decoded[0]


def events(source, row):
    """Same parser for a downloaded segment and a seekable file from an older recording."""
    if "zero" not in row or "at" not in row:
        return []
    handle = io.BytesIO(source) if isinstance(source, bytes) else source
    limit = handle.seek(0, 2)
    at, found = 0, []
    for _ in range(512):
        if at + 8 > limit:
            break
        handle.seek(at)
        header = handle.read(8)
        if len(header) < 8:
            break
        size, kind = struct.unpack(">I4s", header)
        if size == 1:
            size = int.from_bytes(handle.read(8), "big")
        elif not size:
            size = limit - at
        at += size
        length = at - handle.tell()
        if length < 0 or at > limit:
            break
        if kind != b"emsg" or not 0 < length <= 8192:
            continue
        try:
            event = _event(handle.read(length), row)
        except (ArithmeticError, ValueError, LookupError, TypeError, struct.error, ET.ParseError):
            continue
        if event and event not in found:
            found.append(event)
            if len(found) > 16:
                return []
    return found


def distinct(events):
    """The same cue can arrive as tuples from the decoder and lists from disk."""
    seen = set()
    for event in events:
        key = json.dumps(event, sort_keys=True)
        if key not in seen:
            seen.add(key)
            yield event


def ranges(rows):
    """Map even a lone early announcement to every saved segment it covers, before HLS trims or adds gaps."""
    events = list(distinct(event for row in rows for source in ("mpd", "emsg")
                           for event in row.get(source, ())))
    if not events:
        return {}
    spans = adbreaks.dash_ranges(events, tolerance=0)
    ends = [end for _, end in spans]
    result = {}
    for row in rows:
        if "zero" not in row:
            continue
        at = row["at"]
        for i in range(bisect.bisect_right(ends, at), len(spans)):
            start, end = spans[i]
            if start >= at + row["duration"]:
                break
            result.setdefault(row["file"], []).append([max(0, start - at), min(row["duration"], end - at)])
    return result
