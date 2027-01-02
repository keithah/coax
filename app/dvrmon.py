"""Channels DVR monitoring: what every Channels client plays, what the DVR records, and a year of viewing history.

coax already sees its own channels; this watches the whole DVR (live TV from any source, recordings, imported videos,
the web player) by reading its activity every POLL seconds. Nothing here touches a provider line.

Session identity is the DVR's activity key: a key seen first opens a session, a key gone for CLOSE_AFTER polls closes
it and appends it to `<data_dir>/dvr-history.jsonl`. Open sessions are saved to `<data_dir>/cache/dvr-open.json` so a
restart closes them at their last-seen time instead of losing them.

The Channels app on a LAN device answers on port 57000 with its real position and pause state. Those reads happen only
while someone has the Status page open (touch()), and only private (RFC 1918) addresses are ever contacted. The
guide's current programs are read while Status is open or something plays live (so history names the program). Every network call is injected, so tests and server.py decide how requests are made.
"""
import datetime
import ipaddress
import json
import logging
import os
import re
import threading
import urllib.parse
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from app import tunersignal, viewers

log = logging.getLogger("coax.dvrmon")

POLL = 10.0                   # seconds between activity reads
WATCH_WINDOW = 30.0           # device and guide reads only while the Status page asked this recently
CLOSE_AFTER = 2               # polls a key may be missing before its session closes
MIN_SESSION = 10.0            # shorter sessions are not written to history
PAUSE_AFTER = 20.0            # a file position unchanged this long is paused (the activity refreshes about every 10 s)
KEEP_DAYS = 365
OPEN_SAVE = 30.0              # dvr-open.json is written at most this often
DEVICE_PORT = 57000
DEVICE_TIMEOUT = 1.0
STOP_TIMEOUT = 2.0
DEVICE_BACKOFF = 60.0         # a device that did not answer is not asked again for this long
UPCOMING = 24 * 3600
TTL = {"clients": 60, "devices": 300, "channels": 600, "now": 60, "jobs": 60, "rules": 60}
PATHS = {"clients": "/dvr/clients/info", "devices": "/devices", "channels": "/dvr/guide/channels",
         "now": "/devices/ANY/guide/now", "jobs": "/api/v1/jobs", "rules": "/dvr/jobs"}
JOB_OPS = ("stop", "skip", "unskip", "cancel")
JOB_ID = re.compile(r"^\d{9,11}-[\w.-]+$")
URL = re.compile(r"https?://\S+")
RFC1918 = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")]
RECORD = ("key", "kind", "title", "show", "season", "episode", "episode_title", "channel", "channel_name", "client",
          "device", "platform", "brand", "ip", "started", "ended", "watched_s", "delivery", "resolution")
SEARCH = ("title", "show", "episode_title", "channel", "channel_name", "client")

# Activity keys: "0-job-<start>-ch<channel>", "6-file-<id>-<ip>" (app), "8-file<id>-ip<ip>" (web player),
# "3-stream-<device>-<channel>-<ip>" (MPEG-TS live), "7-ch<channel>-d<device>-<session>" (app live) and
# "5-ch<channel>-dANY-ip<ip>" (web player live).
KEY_JOB = re.compile(r"^\d+-job-(\d+-ch(.+))$")
KEY_FILE = re.compile(r"^\d+-file(-?)(\d+)-(ip)?(.+)$")
KEY_STREAM = re.compile(r"^\d+-stream-(.+)-([^-]+)-([^-]+)$")
KEY_LIVE = re.compile(r"^\d+-ch(.+?)-d(.+?)(?:-ip(.+))?$")
STATS = re.compile(r":(?:\s+[\w.-]+=\S*)+\s*$")
AT = re.compile(r"\s+at\s+(\d[\dhms.]*)$")
DATE = re.compile(r"\s*\b\d{4}-\d{2}-\d{2}-\d{4}\b")
EXT = re.compile(r"\.(mpg|mpeg|ts|mkv|mp4|m4v|avi|mov|wmv|webm)$", re.I)
EPISODE = re.compile(r"^(.*?)\s+S(\d{1,9})E(\d{1,9})(?:\s+(.*))?$")


class MonitorError(Exception):
    """An action that cannot be done; `status` is the HTTP status server.py should answer with."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def clean(text):
    """DVR error text can hold stream URLs with tokens: drop every URL before logging or returning it."""
    return URL.sub("<url>", str(text))


def private_ip(ip):
    """True only for an RFC 1918 IPv4 address (ipaddress.is_private also takes documentation and loopback ranges)."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return addr.version == 4 and any(addr in n for n in RFC1918)


def _int(v):
    if isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError, OverflowError):
        return None


def parse_position(text):
    """"1h2m3s" -> 3723.0; None when it is not a position."""
    m = re.fullmatch(r"(?:(\d{1,9})h)?(?:(\d{1,9})m)?(?:(\d{1,9}(?:\.\d+)?)s)?", text or "")
    if not text or not m:
        return None
    return int(m[1] or 0) * 3600 + int(m[2] or 0) * 60 + float(m[3] or 0)


def parse_title(name):
    """A file name as the activity shows it ("Show S03E07 Episode 2026-12-09-0359.mpg") -> its title parts."""
    name = DATE.sub("", EXT.sub("", name.strip())).strip()
    out = {"title": name, "show": "", "season": None, "episode": None, "episode_title": ""}
    m = EPISODE.match(name)
    if m:
        out.update(title=m[1], show=m[1], season=int(m[2]), episode=int(m[3]), episode_title=m[4] or "")
    return out


def _drop_engine(text):
    """Remove the "(Remux Running: 5s)" or "(Transcoder ...)" group, whose own parentheses may nest."""
    m = re.search(r" \((?:Remux|Transcod)", text)
    if not m:
        return text
    depth = 0
    for i in range(m.start() + 1, len(text)):
        depth += {"(": 1, ")": -1}.get(text[i], 0)
        if depth == 0:
            return text[:m.start()] + text[i + 1:]
    return text[:m.start()]


def parse_activity(key, text):
    """One `/dvr` activity entry -> a dict, or None for a key that is neither playback nor a recording.

    kind is "job" (a recording in progress), "live", "recording" (a DVR recording played back), "video" (any other
    file) or "web" (the Channels web player, live or file; it has no name of its own and cannot be stopped)."""
    s = {"key": key, "kind": "", "ip": "", "channel": "", "channel_name": "", "file_id": "", "job_id": "",
         "client": "", "position": None, "title": "", "show": "", "season": None, "episode": None,
         "episode_title": "", "web": False}
    m = KEY_JOB.match(key)
    if m:
        s.update(kind="job", job_id=m[1], channel=m[2])
    elif KEY_FILE.match(key):
        m = KEY_FILE.match(key)
        s.update(file_id=m[2], ip=m[4], web=bool(m[3]) or not m[1])
    elif KEY_STREAM.match(key):
        m = KEY_STREAM.match(key)
        s.update(kind="live", channel=m[2], ip=m[3])
    elif KEY_LIVE.match(key):
        m = KEY_LIVE.match(key)
        s.update(kind="live", channel=m[1], ip=m[3] or "", web=bool(m[3]))
    else:
        return None
    text = STATS.sub("", (text or "").strip())
    if s["kind"] == "job":
        m = re.match(r"Recording ch\S+ for (.+?)(?: until .*)?$", text)
        s["title"] = m[1] if m else ""
        return s
    text = _drop_engine(text)
    m = AT.search(text)
    if m and parse_position(m[1]) is not None:
        s["position"] = parse_position(m[1])
        text = text[:m.start()]
    head, _, s["client"] = text.rpartition(" from ")
    m = re.match(r"Watching ch(\S+)(?: (.+))?$", head)
    if m:
        s["kind"] = "live"
        s["channel"] = s["channel"] or m[1]
        s["channel_name"] = m[2] or ""
    else:
        m = re.match(r"Watching (\w+) (.+)$", head)
        if m:
            s.update(parse_title(m[2]))
            s["kind"] = "recording" if m[1] == "recording" else "video"
    if s["web"]:
        s.update(kind="web", client="Web browser")
    return s


def brand(device, platform, machine_id=""):
    """The device glyph: appletv, iphone, ipad, mac, firetv, googletv, android, web or other."""
    d = ("%s %s" % (device or "", platform or "")).lower()
    if "appletv" in d or "tvos" in d:
        return "appletv"
    if "ipad" in d:
        try:   # the Channels Mac app reports as an iPad, with a name-based (version 5) machine id
            return "mac" if uuid.UUID(machine_id or "").version == 5 else "ipad"
        except ValueError:
            return "ipad"
    if "iphone" in d or re.search(r"\bios\b", d):
        return "iphone"
    if "amazon aft" in d or "firetv" in d:
        return "firetv"
    if "googletv" in d or "chromecast" in d:
        return "googletv"
    if "android" in d:
        return "android"
    return "other"


def _client_id(client):
    value = client.get("id") or client.get("cid") or client.get("ID")
    return value if isinstance(value, str) else ""


def _with_aliases(clients, edits):
    result = []
    for client in clients:
        cid = _client_id(client)
        result.append(dict(client, alias=edits[cid]) if cid in edits else client)
    return result


def match_client(name, ip, clients):
    """Use the same client identity as Status, falling back to a unique address when needed."""
    client = viewers.client_names(clients).get(name)
    if client:
        return client
    at = [c for c in clients if ip and ip in (lan_ip(c), c.get("remote_ip"))]
    return viewers.unique_client(at)


def lan_ip(client):
    """The client's address on the DVR's own network. A client away from home also reports a local_ip, but that is
    an address on its own home network: only seen_from "local" makes it one coax may contact."""
    return client.get("local_ip") if client.get("seen_from") == "local" else None


def current_airing(guide_now, channel, now):
    """The airing on `channel` at `now` from /devices/ANY/guide/now, or None."""
    for row in guide_now or []:
        if str((row.get("Channel") or {}).get("Number")) != str(channel):
            continue
        for a in row.get("Airings") or []:
            if (a.get("Time") or 0) <= now < (a.get("Time") or 0) + (a.get("Duration") or 0):
                return a
    return None


def _device_match(s, st):
    """Trust a 57000 answer only when it plays what the DVR says this session plays."""
    if not isinstance(st, dict) or st.get("status") not in ("playing", "paused"):
        return None
    if s["kind"] == "live":
        return st if str((st.get("channel") or {}).get("number")) == s["channel"] else None
    np = st.get("now_playing") or {}
    if (np.get("title") or "").casefold() != (s["show"] or s["title"]).casefold():
        return None
    if s["season"] is not None and (_int(np.get("season_number")), _int(np.get("episode_number"))) != \
            (s["season"], s["episode"]):
        return None
    return st


def _contradicts(s, st):
    """True when a 57000 answer shows the device is not playing session `s`: nothing playing, another live channel,
    or another title where the last read had matched. A file's title from its name rarely equals the app's own
    title, so without a match before, a title difference alone does not refuse Stop."""
    if not isinstance(st, dict) or st.get("status") not in ("playing", "paused"):
        return True
    if s["kind"] == "live":
        number = (st.get("channel") or {}).get("number")
        return number is not None and str(number) != s["channel"]
    return bool(s.get("dev")) and not _device_match(s, st)


def _http_get(ip, path, timeout):
    import requests
    from app.providers import net
    # stream + read_body: an overall deadline, not only a read timeout (a device answering a byte at a time)
    with requests.get("http://%s:%d%s" % (ip, DEVICE_PORT, path), timeout=timeout, allow_redirects=False,
                      stream=True) as resp:
        resp.raise_for_status()
        return json.loads(net.read_body(resp, time.monotonic() + 3 * timeout, "device status", limit=1 << 20))


def _http_post(ip, path, timeout):
    import requests
    requests.post("http://%s:%d%s" % (ip, DEVICE_PORT, path), timeout=timeout,
                  allow_redirects=False).raise_for_status()


class Monitor:
    """Watches one Channels DVR. poll() does one pass; start() runs it every POLL seconds in a daemon thread.

    dvr(method, path) makes one Channels DVR request and returns its parsed JSON, raising on failure (server.py:
    `lambda m, p: channels_dvr._call(cfg(), m, p, timeout=5)`). device_get(ip, path, timeout) and
    device_post(ip, path, timeout) talk to the Channels app on port 57000 (default: requests). enabled() says whether
    Channels DVR is set; clock() is time.time. Construction closes sessions left in dvr-open.json and prunes history.
    """

    def __init__(self, data_dir, dvr, device_get=None, device_post=None, clock=time.time, enabled=lambda: True,
                 source=lambda: "", tuner_of=lambda channel_id: ""):
        """`source()` names the DVR now configured (its URL): when it changes, every cached read is dropped.
        `tuner_of("coax-12")` is the DVR tuner channel ("<device>/<number>") that playlist channel plays, or ""."""
        self.tuner_of = tuner_of
        self.dvr, self.clock, self.enabled, self.source = dvr, clock, enabled, source
        self._source = None
        self.device_get, self.device_post = device_get or _http_get, device_post or _http_post
        self.history_path = os.path.join(data_dir, "dvr-history.jsonl")
        self.open_path = os.path.join(data_dir, "cache", "dvr-open.json")
        self._lock = threading.Lock()
        self._file_lock = threading.RLock()     # prune() reads under it
        self._halt = threading.Event()
        self._client_reads = []   # alias writes overlapping each client fetch
        self._cache = {}          # name: (expires, value)
        self._failing = set()     # reads failing now (logged once per streak)
        self._skip = {}           # ip: no device read before this time
        self._sessions = {}       # key: open session
        self._view = {}           # recording, upcoming, tuners, disk of the last good read
        self._at = None
        self._error = ""
        self._busy_jobs = None    # job ids recording now, by the last good read; None before one
        self._unwritten = []      # finished sessions a failed history write left, retried each pass
        self._split = []          # history rows of programs that ended on a channel left on, written at the next flush
        self._touched = float("-inf")
        self._saved = float("-inf")
        self._pruned = clock()
        self._restore()
        self.prune()

    # ------------------------------------------------------------ public interface
    def start(self):
        """Run poll() now and every POLL seconds until stop(), in a daemon thread. Returns the thread."""
        t = threading.Thread(target=self._run, name="dvr-monitor", daemon=True)
        t.start()
        return t

    def stop(self):
        self._halt.set()

    def touch(self):
        """The Status page is open: device (57000) and guide reads run for the next WATCH_WINDOW seconds."""
        self._touched = self.clock()

    def poll(self):
        """Read the DVR once and update sessions, the DVR card and history. Never raises: a failed read logs once
        per failure streak and keeps the last good snapshot, marked stale."""
        if not self.enabled():
            # Channels DVR was cleared in Settings: what was playing is over, written at its last-seen time.
            with self._lock:
                closed, self._sessions = list(self._sessions.values()), {}
                self._view, self._busy_jobs = {}, None
            if closed or self._unwritten:
                self._flush([self._record(s) for s in closed], {})
            return
        now = self.clock()
        src = self.source()
        if src != self._source:   # another DVR: its channel names, tuners and jobs are not the old one's
            with self._lock:
                self._cache.clear()
                self._source = src
        try:
            dvr, activity = self.dvr("GET", "/dvr") or {}, self.dvr("GET", "/dvr/activity") or {}
            if not (isinstance(dvr, dict) and isinstance(activity, dict)):   # a login page or another server
                raise ValueError("the answer is not Channels DVR's")
            streams = {s.get("key"): s for s in activity.get("streams") or [] if isinstance(s, dict)}
        except Exception as exc:  # noqa: BLE001 - the DVR may be down; Status keeps the last read
            msg = clean(exc)
            with self._lock:
                self._busy_jobs = None   # what records now is unknown: job actions fall back to the airing times
            if not self._error:
                log.info("dvrmon: could not read Channels DVR activity: %s", msg)
            self._error = msg
            return
        if self._error:
            log.info("dvrmon: Channels DVR answers again")
            self._error = ""
        watched = now - self._touched < WATCH_WINDOW
        clients = self._read("clients", now) or []
        channels = self._read("channels", now) or {}
        # Live sessions read the current programs even with Status closed, so history names the program (cached 60 s).
        guide_now = self._read("now", now) if watched or streams else None
        found = {}
        for key, text in (dvr.get("activity") or {}).items():
            a = parse_activity(key, text)
            if a:
                found[key] = self._enrich(a, streams.get(key) or {}, clients, channels, guide_now, now)
        try:
            self._drop_own(found, activity, now)
        except Exception:  # noqa: BLE001 - one viewer too many beats no fresh Status
            log.exception("dvrmon: could not tell Channels DVR's own connections from the viewers")
        answers = self._ask_devices([a for a in found.values() if a["kind"] != "job"], now) if watched else {}
        view = self._card(found, streams, channels, dvr, now)
        closed = []
        with self._lock:
            for key, a in found.items():
                if a["kind"] != "job":
                    self._update(key, a, answers.get(a["ip"]), now)
            for key in [k for k in self._sessions if k not in found]:
                s = self._sessions[key]
                s["missed"] += 1
                if s["missed"] >= CLOSE_AFTER:
                    closed.append(self._sessions.pop(key))
            self._view, self._at = view, now
            split, self._split = self._split, []
            save = closed or split or now - self._saved >= OPEN_SAVE
            if save:
                self._saved = now
                opened = {k: self._record(s) for k, s in self._sessions.items()}
        if save or closed or self._unwritten:
            if not save:
                with self._lock:
                    opened = {k: self._record(s) for k, s in self._sessions.items()}
            self._flush(split + [self._record(s) for s in closed], opened)
        if now - self._pruned >= 86400:
            self._pruned = now
            self.prune()

    def snapshot(self):
        """What the Status page shows, from the last read (never blocks on the network):

        {"enabled": bool, "stale": bool (the last read failed), "error": str, "at": epoch of the last good read or None,
         "now_playing": [{"key", "kind" ("live"|"recording"|"video"|"web"), "title", "show", "season", "episode",
                          "episode_title", "channel", "channel_name", "client", "device", "platform", "brand", "ip",
                          "started", "position" (s or None), "duration" (s or None), "paused", "delivery",
                          "resolution", "stoppable", "device_id" (the DVR source it is tuned on, or ""),
                          "logo" (coax art path or ""), "art" (coax art path or ""),
                          "signal" (a tuner channel only: an app.tunersignal reading)}],
         "recording": [{"id", "title", "episode_title", "season", "episode", "channel", "channel_name", "start", "end",
                        "series", "logo", "art"}],
         "upcoming": [same as recording plus "skipped"; jobs starting within 24 h, soonest first],
         "tuners": {"in_use", "total", "sources": [{"name", "in_use", "total"}]}, "disk": {"free", "total"}}

        Live position/duration are the current program's (now - start, length); a file's is its playback position and
        length (length only when the device answered). Art paths are /api/dvr/art/{logo,file,airing,job}/<id>."""
        now = self.clock()
        with self._lock:
            playing = [self._playing(s, now) for s in self._sessions.values() if not s["missed"]]
            view = dict(self._view)
        playing.sort(key=lambda p: p["started"])
        return {"enabled": bool(self.enabled()), "stale": bool(self._error), "error": self._error, "at": self._at,
                "now_playing": playing, "recording": view.get("recording", []), "upcoming": view.get("upcoming", []),
                "tuners": view.get("tuners", {"in_use": 0, "total": 0, "sources": []}),
                "disk": view.get("disk", {"free": 0, "total": 0})}

    def art_source(self, kind, ident):
        """The image URL behind a coax art path, from this monitor's own cached reads (never from the browser):
        kind "logo" (channel number: the guide's channel Image, absolute or DVR-relative), "airing" (channel number:
        the current program's Image), "job" (job id: its image_url) or "file" (file id: the DVR's preview path).
        None when unknown."""
        ident = str(ident)
        if kind == "file":
            return "/dvr/files/%s/preview.jpg" % ident if ident.isdigit() else None
        if kind == "logo":
            return ((self._cached("channels") or {}).get(ident) or {}).get("Image") or None
        if kind == "airing":
            return (current_airing(self._cached("now"), ident, self.clock()) or {}).get("Image") or None
        if kind == "job":
            job = next((j for j in self._cached("jobs") or [] if j.get("id") == ident), None)
            return ((job or {}).get("item") or {}).get("image_url") or None
        return None

    def stop_playback(self, key):
        """Stop what the session `key` plays on its device. The address comes from the last read, never the
        browser, and only a private IPv4 running the Channels app is contacted (status probe, then stop).
        Raises MonitorError."""
        with self._lock:
            s = dict(self._sessions.get(key) or {})
        if not s or s["missed"]:
            raise MonitorError("that session is no longer playing", 404)
        if s["kind"] == "web" or not private_ip(s["ip"]):
            raise MonitorError("only a Channels app on the local network can be stopped", 400)
        try:
            answer = self.device_get(s["ip"], "/api/status", STOP_TIMEOUT)
        except Exception:  # noqa: BLE001 - reported to the user below
            raise MonitorError("the Channels app on %s does not answer" % s["client"], 502)
        if _contradicts(s, answer):   # it moved on since the last read: never stop what was not chosen
            raise MonitorError("%s is playing something else now" % s["client"], 409)
        try:
            self.device_post(s["ip"], "/api/stop", STOP_TIMEOUT)
        except Exception as exc:  # noqa: BLE001
            raise MonitorError("could not stop playback on %s: %s" % (s["client"], clean(exc)), 502)
        log.info("dvrmon: stopped playback on %s", s["client"])

    def job_action(self, job_id, op):
        """op on a DVR job: "stop" (a running recording; the partial file is kept), "skip"/"unskip" (series-pass
        episodes only) or "cancel" (one-time recordings not yet started). The series pass check reads /dvr/jobs fresh.
        Raises MonitorError."""
        if op not in JOB_OPS:
            raise MonitorError("unknown job action", 400)
        if not JOB_ID.match(str(job_id or "")):
            raise MonitorError("not a job id", 400)
        try:
            jobs = self.dvr("GET", PATHS["rules"]) or []
        except Exception as exc:  # noqa: BLE001
            raise MonitorError("could not read Channels DVR jobs: %s" % clean(exc), 502)
        job = next((j for j in jobs if j.get("ID") == job_id), None)
        if not job:
            raise MonitorError("Channels DVR has no such job", 404)
        series, now = bool(job.get("RuleID")), self.clock()
        start = job.get("Time") or 0
        # The activity says what records now (a job runs through its padding); the airing window is the fallback.
        with self._lock:
            busy = self._busy_jobs
        running = job_id in busy if busy is not None else start <= now < start + (job.get("Duration") or 0)
        if op == "stop" and not running:
            raise MonitorError("that recording is not running", 409)
        if op in ("skip", "unskip") and not series:
            raise MonitorError("only a series pass episode can be skipped; cancel a one-time recording", 409)
        if op == "cancel" and (series or running or start <= now):
            raise MonitorError("a series pass episode is skipped, not canceled" if series
                               else "that recording has started; stop it instead", 409)
        method, path = ("DELETE", "/dvr/jobs/" + job_id) if op in ("stop", "cancel") else \
            ("PUT", "/dvr/jobs/%s/%s" % (job_id, op))
        try:
            self.dvr(method, path)
        except Exception as exc:  # noqa: BLE001
            raise MonitorError("Channels DVR refused: %s" % clean(exc), 502)
        with self._lock:
            self._cache.pop("jobs", None)
            self._cache.pop("rules", None)
            # Show the result now, not at the next read: a stopped or canceled job leaves the card, a skip marks it.
            view = dict(self._view)
            for part in ("recording", "upcoming"):
                rows = [r for r in view.get(part) or [] if not (r["id"] == job_id and op in ("stop", "cancel"))]
                view[part] = [dict(r, skipped=op == "skip") if r["id"] == job_id and op in ("skip", "unskip") else r
                              for r in rows]
            self._view = view
        log.info("dvrmon: %s job %s", op, job_id)

    def history(self, days=7, device="", q="", offset=0, limit=50, shown=str, aliases=None):
        """Finished sessions that started within `days` (1 to 365), newest first, filtered by device (client name)
        and text (title, show, episode, channel or client including aliases, any case, as `shown` gives it to who asks):

        {"sessions": [record...] (RECORD fields; kind live|recording|video|web), "total": matching count,
         "devices": [{"name", "brand"}] (every device in the range, unfiltered),
         "stats": {"sessions", "hours", "average_seconds", "devices", "top_channel", "per_day": [{"day": "YYYY-MM-DD", "hours"}]
                   (local days, oldest first, every day of the range), "top_devices": [{"name", "brand", "hours",
                   "sessions"}], "top_channels": [{"name", "hours", "sessions"}], "top_titles": [same]}}
        """
        now, days = self.clock(), max(1, min(int(days or 7), KEEP_DAYS))
        # By start, as the per-day chart counts them, so its bars add up to the hours.
        rows = [r for r in self._load() if (r.get("started") or 0) >= now - days * 86400]
        return history_page(rows, now, days, device, q, offset, limit, shown, aliases)

    def prune(self):
        """Drop history older than KEEP_DAYS (rewritten through a temp file)."""
        cut = self.clock() - KEEP_DAYS * 86400
        with self._file_lock:
            rows = self._load()
            keep = [r for r in rows if (r.get("ended") or 0) >= cut]
            if len(keep) == len(rows):
                return
            tmp = self.history_path + ".tmp"
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    f.writelines(json.dumps(r) + "\n" for r in keep)
                os.replace(tmp, self.history_path)
            except OSError as exc:   # the history stays as it was; the next daily prune tries again
                log.info("dvrmon: could not prune history (%s)", type(exc).__name__)

    # ------------------------------------------------------------ reads
    def _run(self):
        while True:
            try:
                self.poll()
            except Exception:  # noqa: BLE001 - one bad pass (an odd answer, a full disk) must not end monitoring
                log.exception("dvrmon: a pass failed")
            if self._halt.wait(POLL):
                return

    def registry(self):
        """Only a unique hostname can identify a client for a write from history."""
        if self._source != self.source():
            return {}, {}
        clients = self._cached("clients") or []
        unique = {}
        for c in clients:
            host = c.get("hostname")
            if isinstance(host, str) and host:
                unique[host] = c if host not in unique else {}
        names, ids = {}, {}
        for host, c in unique.items():
            alias = c.get("alias") or c.get("Alias")
            cid = _client_id(c)
            if isinstance(alias, str) and alias:
                names[host] = alias
            if isinstance(cid, str) and cid:
                ids[host] = cid
        return names, ids

    def renamed(self, cid, alias):
        with self._lock:
            for edits in self._client_reads:
                edits[cid] = alias
            if "clients" not in self._cache:
                return
            expires, clients = self._cache["clients"]
            self._cache["clients"] = (expires, _with_aliases(clients, {cid: alias}))

    def _cached(self, name):
        with self._lock:
            return (self._cache.get(name) or (0, None))[1]

    def _read(self, name, now):
        """A cached secondary read; on failure the last value stays and the failure is logged once per streak."""
        with self._lock:
            hit = self._cache.get(name)
            if hit and now < hit[0]:
                return hit[1]
            source, edits = self._source, {}
            if name == "clients":
                self._client_reads.append(edits)
        try:
            return self._fetch(name, now, hit, source, edits)
        finally:
            if name == "clients":
                with self._lock:
                    self._client_reads = [e for e in self._client_reads if e is not edits]

    def _fetch(self, name, now, hit, source, edits):
        try:
            value = self.dvr("GET", PATHS[name])
            if not isinstance(value, dict if name == "channels" else list):
                raise ValueError("the answer is not Channels DVR's")
        except Exception as exc:  # noqa: BLE001 - logged; the card shows what it has
            if name not in self._failing:
                self._failing.add(name)
                log.info("dvrmon: could not read %s: %s", PATHS[name], clean(exc))
            if name == "clients":
                return self._cached(name)
            return hit[1] if hit else None
        # One malformed entry must not wedge every later poll on this cached answer: keep dicts only.
        if isinstance(value, list):
            value = [row for row in value if isinstance(row, dict)]
        elif name == "channels" and isinstance(value, dict):
            value = {k: v for k, v in value.items() if isinstance(v, dict)}
        self._failing.discard(name)
        expires = now + TTL[name]
        if name == "now":   # read again as soon as a current program ends, on a channel someone watches: the end
            # of any program on any channel of any source (hundreds, staggered) meant a read at every poll
            with self._lock:
                watching = {str(s.get("channel")) for s in self._sessions.values()}
            ends = [a["Time"] + a["Duration"] for row in value if isinstance(row, dict)
                    and str((row.get("Channel") or {}).get("Number")) in watching
                    for a in row.get("Airings") or [] if isinstance(a, dict)
                    and isinstance(a.get("Time"), (int, float)) and isinstance(a.get("Duration"), (int, float))
                    and a["Time"] + a["Duration"] > now]
            expires = min([expires] + ends)
        with self._lock:
            if name == "clients":
                if source != self._source:
                    return self._cache.get(name, (0, []))[1]
                # A rename can complete even during the first read, before we have a cache.
                if edits:
                    value = _with_aliases(value, edits)
            self._cache[name] = (expires, value)
        return value

    def _enrich(self, a, stream, clients, channels, guide_now, now):
        if a["kind"] == "web":
            a.update(device="", platform="", brand="web")
        elif a["kind"] != "job":
            c = match_client(a["client"], a["ip"], clients)
            a.update(client=c.get("hostname") or a["client"], device=c.get("device") or "",
                     platform=c.get("platform") or "", brand=brand(c.get("device"), c.get("platform"),
                                                                   c.get("machine_id")))
            a["ip"] = a["ip"] or lan_ip(c) or c.get("remote_ip") or ""
        a["channel"] = str(stream.get("channel") or a["channel"])
        a["coax_id"] = None
        a["device_id"] = (stream.get("tuner") or {}).get("device_id") or ""
        if a["channel"]:
            a["channel_name"] = (channels.get(a["channel"]) or {}).get("Name") or a["channel_name"]
        fmt = stream.get("source_format") or {}
        a["signal"] = tunersignal.parse_dvr(stream, now)
        a["raw_signal"] = stream["tuner"]["signal"] if a["signal"] else None
        a["delivery"] = stream.get("delivery") or ""
        a["resolution"] = "%dp" % fmt["height"] if _int(fmt.get("height")) else ""
        a["program"] = None
        if a["channel"] and not a["file_id"] and a["kind"] != "job":
            air = current_airing(guide_now, a["channel"], now)
            if air:
                a.update(title=air.get("Title") or "", show=air.get("Title") or "",
                         episode_title=air.get("EpisodeTitle") or air.get("EventTitle") or "",
                         season=_int(air.get("SeasonNumber")), episode=_int(air.get("EpisodeNumber")),
                         program=(air["Time"], air.get("Duration") or 0))
            a["title"] = a["title"] or a["channel_name"] or "ch" + a["channel"]
        return a

    def _drop_own(self, found, activity, now):
        """Channels DVR connects to itself for a playlist channel at its own tuner address, and lists that connection
        as one more viewer (one per tuner channel, viewers and recordings alike). Leave it out of `found`, and give
        its signal figures to the plays it feeds."""
        fed = {}      # tuner channel: the activity keys it feeds
        ids = None
        for row in (activity.get("streams") or []) + (activity.get("recordings") or []):
            tuner = row.get("tuner") if isinstance(row, dict) else None
            if not isinstance(tuner, dict) or not str(tuner.get("device_id") or "").startswith("M3U-"):
                continue
            if ids is None:   # shortcut: the cached list (5 min) misses a game just added; its viewer counts twice until then
                ids = {(d.get("DeviceID"), str(c.get("GuideNumber"))): str(c.get("ID") or "")
                       for d in self._read("devices", now) or [] for c in d.get("Channels") or [] if isinstance(c, dict)}
            channel_id = ids.get((tuner["device_id"], str(tuner.get("channel"))))
            # Status can join the viewers even before the separate watcher cache has read this source.
            play = found.get(row.get("key"))
            if play and play["kind"] == "live" and tuner["device_id"].startswith("M3U-coax"):
                if match := re.fullmatch(r"coax-([0-9]{1,10})", channel_id or ""):
                    play["coax_id"] = int(match[1])
            on = self.tuner_of(channel_id) if channel_id else ""
            if on:
                fed.setdefault(on, []).append(row.get("key"))
        host = urllib.parse.urlsplit(self.source() or "").hostname

        def rank(key):    # the DVR's own address or loopback, else a Docker one, else any: one of them is the DVR's
            ip = found[key]["ip"]
            return 0 if ip in (host, "127.0.0.1", "::1") else 1 if private_ip(ip) and ip.startswith("172.") else 2
        for on, keys in fed.items():
            device, _, number = on.rpartition("/")
            rows = [k for k in found if (m := KEY_STREAM.match(k)) and (m[1], m[2]) == (device, number) and k.startswith("6-")]
            if rows:
                source = found.pop(min(rows, key=rank))
                for key in keys:
                    if key in found and not found[key]["signal"]:
                        found[key].update(signal=source["signal"], raw_signal=source["raw_signal"])

    def _ask_devices(self, sessions, now):
        """{ip: status answer} from the Channels app on each private, non-web address, asked in parallel."""
        ips = sorted({s["ip"] for s in sessions if s["kind"] != "web" and private_ip(s["ip"])
                      and now >= self._skip.get(s["ip"], 0)})
        if not ips:
            return {}

        def ask(ip):
            try:
                return ip, self.device_get(ip, "/api/status", DEVICE_TIMEOUT)
            except Exception:  # noqa: BLE001 - not every client runs the Channels app with its API on
                self._skip[ip] = now + DEVICE_BACKOFF
                return ip, None

        with ThreadPoolExecutor(max_workers=min(8, len(ips))) as pool:
            return dict(pool.map(ask, ips))

    # ------------------------------------------------------------ sessions
    def _update(self, key, a, answer, now):
        s = self._sessions.get(key)
        if s is None:
            s = self._sessions[key] = {"started": now, "last_seen": now, "watched_s": 0.0, "paused": False,
                                       "reported": a["position"], "moved_at": now, "dev": None}
        elif not s["paused"]:
            s["watched_s"] += min(now - s["last_seen"], CLOSE_AFTER * POLL)
        if s.get("program") and a.get("program") and a["program"][0] != s["program"][0]:
            # A channel left on: the program that ended is its own history row, under its own title, and the
            # next one starts counting here. One row for the whole sitting carried the last program's title.
            self._split.append(dict(self._record(s), ended=now))
            s.update(started=now, watched_s=0.0)
        # A repeated DVR sample has its original time even when the poll succeeded.
        if a.get("signal") and s.get("signal") and a["raw_signal"] == s.get("raw_signal"):
            a["signal"] = s["signal"]
        s.update(a, last_seen=now, missed=0)
        if a["position"] != s["reported"]:
            s["reported"], s["moved_at"] = a["position"], now
        st = _device_match(s, answer)
        s["dev"] = (now, st) if st else None
        if st:
            s["paused"] = st["status"] == "paused"
        else:
            s["paused"] = s["reported"] is not None and now - s["moved_at"] >= PAUSE_AFTER

    def _playing(self, s, now):
        p = {k: s.get(k) for k in RECORD if k not in ("ended", "watched_s")}
        position = duration = None
        if s["program"]:
            position, duration = now - s["program"][0], s["program"][1]
        elif s["dev"]:
            at, st = s["dev"]
            position = (st.get("playback_time") or 0) + (0 if s["paused"] else min(now - at, POLL))
            duration = (st.get("now_playing") or {}).get("duration")
        elif s["reported"] is not None:
            # shortcut: carried forward at most one poll, so a pause found 20 s later may step back up to 10 s
            position = s["reported"] + (0 if s["paused"] else min(now - s["moved_at"], POLL))
        if s.get("coax_id") is not None:
            p["coax_id"] = s["coax_id"]
        p.update(position=position, duration=duration, paused=s["paused"], device_id=s.get("device_id", ""),
                 stoppable=s["kind"] != "web" and private_ip(s["ip"]),
                 logo="/api/dvr/art/logo/%s" % s["channel"] if s["channel"] else "",
                 art="/api/dvr/art/file/%s" % s["file_id"] if s["file_id"] else
                 # the program's start in the address: a new program is a new picture, not the cached one
                 "/api/dvr/art/airing/%s?t=%s" % (s["channel"], s["program"][0]) if s["program"] else "")
        if s.get("signal") and now - s["signal"]["at"] < tunersignal.STALE:   # a failed DVR read keeps old sessions
            p["signal"] = s["signal"]
        return p

    def _card(self, found, streams, channels, dvr, now):
        """Recording now, coming up, tuners and disk for the DVR card."""
        jobs = {j.get("id"): j for j in self._read("jobs", now) or []}
        series = {j.get("ID"): bool(j.get("RuleID")) for j in self._read("rules", now) or []}

        def job_row(jid, j, title=""):
            item = j.get("item") or {}
            ch = str((j.get("channels") or [""])[0] or "")
            return {"id": jid, "title": item.get("title") or j.get("name") or title,
                    "episode_title": item.get("episode_title") or "", "season": _int(item.get("season_number")),
                    "episode": _int(item.get("episode_number")), "channel": ch,
                    "channel_name": (channels.get(ch) or {}).get("Name") or "", "start": j.get("start_time"),
                    "end": j.get("end_time"), "series": series.get(jid, False),
                    "logo": "/api/dvr/art/logo/%s" % ch if ch else "",
                    "art": "/api/dvr/art/job/%s" % jid if item.get("image_url") else ""}

        recording = []
        for a in found.values():
            if a["kind"] == "job":
                row = job_row(a["job_id"], jobs.get(a["job_id"]) or {"channels": [a["channel"]]}, a["title"])
                row["start"] = row["start"] or _int(a["job_id"].split("-")[0])
                recording.append(row)
        busy = {r["id"] for r in recording}
        with self._lock:   # recording now by the DVR's own activity, padding and extensions included
            self._busy_jobs = busy
        upcoming = [dict(job_row(jid, j), skipped=bool(j.get("skipped"))) for jid, j in jobs.items()
                    if jid not in busy and now < (j.get("start_time") or 0) <= now + UPCOMING]
        recording.sort(key=lambda r: r["start"] or 0)
        upcoming.sort(key=lambda r: r["start"])
        # Tuners in use: distinct (source, channel) of live streams plus channels being recorded
        used = {((s.get("tuner") or {}).get("device_id"), str((s.get("tuner") or {}).get("channel")))
                for s in streams.values() if s.get("kind") == "live" and s.get("tuner")}
        used |= {((channels.get(r["channel"]) or {}).get("DeviceID"), r["channel"]) for r in recording}
        sources = [{"id": d.get("DeviceID"), "name": d.get("FriendlyName") or d.get("DeviceID"),
                    "total": _int(d.get("TunerCount")) or 0} for d in self._read("devices", now) or []
                   if not d.get("Disabled") and "VIRTUAL" not in (d.get("DeviceID"), d.get("Provider"))
                   and (_int(d.get("TunerCount")) or 0) > 0 and d.get("Channels")]   # a source with no channels tunes nothing
        for src in sources:
            src["in_use"] = sum(1 for dev, _ in used if dev == src["id"])
            del src["id"]
        disk = dvr.get("disk") or {}
        return {"recording": recording, "upcoming": upcoming, "disk": {"free": disk.get("free") or 0,
                                                                       "total": disk.get("total") or 0},
                "tuners": {"in_use": sum(s["in_use"] for s in sources), "total": sum(s["total"] for s in sources),
                           "sources": sources}}

    # ------------------------------------------------------------ history files
    def _record(self, s):
        r = {k: s.get(k) for k in RECORD}
        r.update(ended=s["last_seen"], watched_s=round(s["watched_s"], 1))
        return r

    def _write(self, r):
        if r["ended"] - r["started"] < MIN_SESSION:
            return
        with self._file_lock:
            with open(self.history_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(r) + "\n")

    def _load(self):
        try:
            with self._file_lock, open(self.history_path, encoding="utf-8") as f:   # never half of a line being added
                lines = f.readlines()
        except FileNotFoundError:
            return []
        rows = []
        for line in lines:
            try:
                row = json.loads(line)
                if not isinstance(row, dict):   # valid JSON that is no record: prune() and history() read fields
                    raise ValueError(line)
                rows.append(row)
            except ValueError:
                log.info("dvrmon: skipped a damaged history line")
        return rows

    def _flush(self, records, opened):
        """Append finished sessions (and any a failed write left) to history, then checkpoint the open ones. Those a
        full or read-only disk refuses stay in memory and in the checkpoint, so the next pass or a restart writes
        them; once written they leave the checkpoint at once (_restore also skips a record history already has,
        so a stop between the append and the checkpoint replacement cannot write it twice)."""
        pending, self._unwritten = self._unwritten + records, []
        for i, r in enumerate(pending):
            try:
                self._write(r)
            except OSError as exc:
                log.info("dvrmon: could not write history (%s)", type(exc).__name__)
                self._unwritten = pending[i:]
                break
        self._save_open(dict(opened, **{"unwritten-%d" % i: r for i, r in enumerate(self._unwritten)}))

    def _save_open(self, opened):
        try:
            os.makedirs(os.path.dirname(self.open_path), exist_ok=True)
            tmp = self.open_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(opened, f)
            os.replace(tmp, self.open_path)
        except OSError as exc:
            log.info("dvrmon: could not save open sessions (%s)", type(exc).__name__)

    def _restore(self):
        """Close the sessions a restart left open, at their last-seen time. A record already in history (the
        append landed but the checkpoint replacement did not) is not written twice; one whose write fails stays
        in the checkpoint, so the next start writes only what is left."""
        try:
            with open(self.open_path, encoding="utf-8") as f:
                opened = json.load(f)
        except FileNotFoundError:
            return
        except (OSError, ValueError) as exc:
            log.info("dvrmon: could not read open sessions (%s)", type(exc).__name__)
            opened = {}
        # History may already hold this session closed later than the checkpoint (the append
        # landed, the checkpoint replace did not): superseded by (key, started) with ended >=.
        latest = {}
        for r in self._load():
            if isinstance(r, dict) and isinstance(r.get("started"), (int, float)) and isinstance(r.get("ended"), (int, float)):
                k = (r.get("key"), r.get("started"))
                latest[k] = max(latest.get(k, r["ended"]), r["ended"])
        left = []
        for r in (opened.values() if isinstance(opened, dict) else []):
            if not (isinstance(r, dict) and isinstance(r.get("started"), (int, float))
                    and isinstance(r.get("ended"), (int, float))):
                continue
            if latest.get((r.get("key"), r.get("started")), -1) >= r["ended"]:
                continue    # written before the restart: the checkpoint is simply stale
            try:
                self._write(r)
            except OSError as exc:
                log.info("dvrmon: could not write the open sessions to history (%s)", type(exc).__name__)
                left.append(r)
        if left:
            self._save_open({"unwritten-%d" % i: r for i, r in enumerate(left)})
        else:
            try:   # every record preserved: a file that cannot be read must not stop every later start
                os.remove(self.open_path)
            except OSError:
                pass


def history_page(rows, now, days, device, q, offset, limit, shown, aliases=None):
    devices = {}
    for r in rows:
        if r.get("client"):
            devices[r["client"]] = r.get("brand") or "other"
    if device:
        rows = [r for r in rows if r.get("client") == device]
    if q:
        q = q.casefold()
        rows = [r for r in rows if any(q in shown(r.get(k) or "").casefold() for k in SEARCH)
                or q in (aliases or {}).get(r.get("client"), "").casefold()]
    rows.sort(key=lambda r: r.get("started") or 0, reverse=True)
    offset, limit = max(0, int(offset or 0)), max(1, min(int(limit or 50), 500))
    return {"sessions": rows[offset:offset + limit], "total": len(rows), "stats": _stats(rows, days, now),
            "devices": [{"name": n, "brand": b} for n, b in sorted(devices.items(), key=lambda d: d[0].casefold())]}


def _stats(rows, days, now):
    def top(field):
        out = {}
        for r in rows:
            name = field(r)
            if name:
                t = out.setdefault(name, {"name": name, "hours": 0.0, "sessions": 0})
                t["hours"] += (r.get("watched_s") or 0) / 3600
                t["sessions"] += 1
        return [dict(t, hours=round(t["hours"], 2))
                for t in sorted(out.values(), key=lambda t: (-t["hours"], t["name"]))[:10]]

    # Every calendar day the range touches, its first partial day included (a 23-hour DST day is never skipped).
    first, today = datetime.date.fromtimestamp(now - days * 86400), datetime.date.fromtimestamp(now)
    per_day = {(first + datetime.timedelta(days=i)).isoformat(): 0.0 for i in range((today - first).days + 1)}
    for r in rows:
        day = time.strftime("%Y-%m-%d", time.localtime(r.get("started") or 0))
        if day in per_day:
            per_day[day] += (r.get("watched_s") or 0) / 3600
    devices = top(lambda r: r.get("client"))
    brands = {r.get("client"): r.get("brand") or "other" for r in rows}
    channels = top(lambda r: r.get("channel_name") or r.get("channel"))
    watched = sum((r.get("watched_s") or 0) for r in rows)
    return {"sessions": len(rows), "hours": round(watched / 3600, 2),
            "average_seconds": round(watched / len(rows)) if rows else 0,
            "devices": len({r.get("client") for r in rows if r.get("client")}),
            "top_channel": channels[0]["name"] if channels else "",
            "per_day": [{"day": d, "hours": round(h, 2)} for d, h in per_day.items()],
            "top_devices": [dict(d, brand=brands.get(d["name"], "other")) for d in devices],
            "top_channels": channels, "top_titles": top(lambda r: r.get("show") or r.get("title"))}
