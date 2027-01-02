"""What coax's own apps say they are playing (POST /client/v1/playing), for the Status page: a protected channel's video
never passes through coax, so only the player knows that it still plays, how far it is and how well.

Quality uses the names and units of CMCD version 2 (CTA-5004-B), each value a plain number. Kept in memory only.
"""
import re
import threading
import time

EVERY = 30       # seconds between an app's reports, in capabilities
PLAY_FOR = 90    # a play without a report this long is over: an app that was killed says nothing
PER_VIEWER = 8   # plays of one device, or of one address without a device
STREAMS = ("fairplay", "widevine", "hls", "ts")
STATES = {"s": "starting", "p": "playing", "k": "seeking", "r": "rebuffering", "a": "paused", "e": "ended",
          "f": "error", "q": "ended"}
NUMBERS = ("br", "tb", "bl", "mtp", "ltc", "msd", "bsa", "bsda", "dfa", "pr")   # kbps, ms and counts
MOST = 1e9
PLAY_ID = re.compile(r"[A-Za-z0-9-]{8,64}")


def number(value):
    """A number an app sent, None for anything else: one figure it got wrong must not cost the rest of its report."""
    if type(value) not in (int, float) or not 0 <= value <= MOST:   # NaN is in no range
        return None
    return value


def read(body, text):
    """One report as it is kept. ValueError when it does not say what plays. text cleans a player's own words."""
    cmcd = body.get("cmcd") if isinstance(body.get("cmcd"), dict) else {}
    play, kind, stream, sta = (body.get("play"), body.get("kind"), body.get("stream"), cmcd.get("sta"))
    if not isinstance(play, str) or not PLAY_ID.fullmatch(play):
        raise ValueError("play must be the play's own id, 8 to 64 letters, digits and dashes")
    if kind not in ("channel", "recording"):
        raise ValueError("kind must be channel or recording")
    if stream not in STREAMS:
        raise ValueError("stream must be one of " + ", ".join(STREAMS))
    if not isinstance(sta, str) or sta not in STATES:
        raise ValueError("cmcd.sta must be one of " + ", ".join(STATES))
    found = {key: number(body.get(key)) for key in ("elapsed", "position", "duration", "width", "height", "fps")}
    quality = {key: number(cmcd.get(key)) for key in NUMBERS}
    errors = cmcd.get("ec") if isinstance(cmcd.get("ec"), list) else []
    quality["ec"] = [text(e)[:80] for e in errors[:5] if isinstance(e, str)] or None
    return {"play": play, "kind": kind, "stream": stream, "state": STATES[sta],
            **{k: v for k, v in found.items() if v is not None},
            "quality": {k: v for k, v in quality.items() if v is not None}}


# The client sends codes only. Never accept a free-form player message in an automatic fallback log.
_FALLBACK = re.compile(
    r"(?:direct|warp) (?:manifest|certificate|challenge|license|key-session|playback|timeout|ended|unreachable)"
    r"(?: (?:HTTP|NSURLErrorDomain|AVFoundationErrorDomain|NSOSStatusErrorDomain|CoreMediaErrorDomain|NSCocoaErrorDomain|other)"
    r" -?[0-9]{1,19}){0,2}")


def fairplay_fallback(body, report):
    """Up to two FairPlay attempts, in the order the viewer tried them."""
    attempts = body.get("fairplay_fallback")
    if (report["kind"] != "channel" or report["stream"] not in ("ts", "hls")
            or report["state"] not in ("starting", "playing", "rebuffering")
            or not isinstance(attempts, list) or not 1 <= len(attempts) <= 2):
        return ""
    return ", ".join(a if isinstance(a, str) and _FALLBACK.fullmatch(a) else "invalid attempt" for a in attempts)


class Plays:
    def __init__(self):
        self._lock = threading.Lock()
        self._plays = {}   # {(user, device id or address, play): row}

    def _drop_silent(self, now):
        self._plays = {k: p for k, p in self._plays.items() if p["seen"] + PLAY_FOR > now}

    def note(self, user, device, ip, target, name, report, fallback=""):
        """Keep a report. True for the first one of the play that says it failed: an app tries a dead channel again and
        again. None for one that arrives after the end of its play: an ended play stays, unlisted, until it runs out, so
        that such a report does not bring it back.
        The second result is the first FairPlay fallback of this play, independent of any final failure."""
        who, now = device["id"] if device else ip, time.monotonic()
        key = (user, who, report["play"])
        with self._lock:
            self._drop_silent(now)
            old = self._plays.get(key)
            if old and old["state"] == "ended":
                return None, ""
            same = old if old and old["target"] == target else {}
            row = dict(report, user=user, device=device["name"] if device else "", device_id=device["id"] if device else None, client_ip=ip,
                       target=target, channel=name, seen=now, started=same.get("started", now), program=same.get("program"))
            if "elapsed" in report:   # the app's own count: it outlives a coax restart
                row["started"] = now - report["elapsed"]
            # The start delay is sent once.
            if "msd" in same.get("quality", {}):
                row["quality"] = dict({"msd": same["quality"]["msd"]}, **row["quality"])
            row["failed"] = same.get("failed", False) or report["state"] == "error"
            row["logged_fallback"] = same.get("logged_fallback", False) or bool(fallback)
            self._plays[key] = row
            mine = sorted((k for k in self._plays if k[:2] == key[:2]), key=lambda k: self._plays[k]["seen"])
            for extra in mine[:-PER_VIEWER]:
                del self._plays[extra]
            return row["failed"] and not same.get("failed"), "" if same.get("logged_fallback") else fallback

    def needs_program(self, user, device, ip, play):
        """True when the program that is on is not known, or is over."""
        with self._lock:
            row = self._plays.get((user, device["id"] if device else ip, play))
            return bool(row) and row["state"] != "ended" and time.time() >= (row["program"] or {}).get("until", 0)

    def set_program(self, user, device, ip, play, target, program):
        """program: {"title", "start", "end"}, or None for a guide without one, asked again in 5 minutes."""
        with self._lock:
            row = self._plays.get((user, device["id"] if device else ip, play))
            if row and row["target"] == target:
                row["program"] = dict(program or {}, until=program["end"] if program else time.time() + 300)

    def rows(self):
        """The plays for the Status page, each with its "target" (kind, id)."""
        now = time.monotonic()
        with self._lock:
            self._drop_silent(now)
            out = []
            for key, p in self._plays.items():
                if p["state"] == "ended":
                    continue
                row = {k: v for k, v in p.items() if k not in ("seen", "started", "elapsed", "play", "program", "failed", "logged_fallback")}
                row.update(key="~".join(key), seconds=round(now - p["started"], 1), reported=round(now - p["seen"], 1))
                if (p["program"] or {}).get("title"):
                    row["program"] = {k: p["program"][k] for k in ("title", "start", "end")}
                out.append(row)
            return out


def join(plays, sessions):
    """Put each play of a clear channel on the viewer coax streams it to, as that client's "app": the one its device
    opened, else one at its address that no other device did (an app can reach coax by two addresses). One without a
    viewer of its own (HLS players share one) becomes one more client of the channel's session. Returns the plays no
    session has: protected ones and recordings."""
    live = [s for s in sessions if s.get("kind") != "watch"]
    free = [(str(c.get("channel_id", s.get("channel_id"))), c, c.pop("device_id", None))
            for s in live for c in s.get("clients") or []]
    left, rest = [], []

    def take(play, fits):
        found = next((f for f in free if f[0] == play["target"][1] and fits(*f[1:])), None)
        if found:
            free.remove(found)
            found[1]["app"] = play
        return found

    for p in plays:
        device = p.pop("device_id", None)
        if p["target"][0] != "channel" or p["stream"] not in ("hls", "ts"):
            left.append(p)
        elif not (device and take(p, lambda _c, opened, device=device: opened == device)):
            rest.append(p)
    for p in rest:   # after every device has its own
        if take(p, lambda c, opened, ip=p["client_ip"]: not opened and c.get("ip") == ip):
            continue
        target = p["target"][1]
        session, channel_id = next(((s, i) for s in live for i in (s.get("channel_id"), *(c.get("channel_id") for c in s.get("clients") or []))
                                    if str(i) == target), (None, None))
        if session is None:
            left.append(p)
            continue
        session["clients"].append({"ip": p["client_ip"], "user_agent": "", "connected": p["seconds"], "channel_id": channel_id, "app": p})
    return left
