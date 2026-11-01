"""Plays a provider's movie or episode for Channels DVR: /vod/<provider>/<m|e>/<id>.<ext>, bytes as they are.

No transcoding: a file downloads many times faster than it plays (about 20x through the owner's VPN), so the
player keeps its own buffer, and the formats (4K, HEVC, Dolby Vision, Atmos in MKV) are the player's business.

A player opens several connections to coax for one play: at the start it reads the beginning, then the index at
the end of the file (MKV cues, MP4 moov), then the beginning again; a fast forward is a burst of a dozen seeks
in a few seconds, up to three open at once. The provider must never see more than one connection per play, or a
one-connection line answers 509 and a recording on the line can die. So, per play (one viewer, one provider):

- the play holds one line slot in the hub (Hub.vod_hold), like a tune, for as long as it lasts and a few seconds
  after its last request, so a seek never loses the line to someone else between two requests;
- one provider connection at a time, read in order by one reader: a request for bytes the reader holds or will
  reach soon (from where it holds bytes to JOIN past its read position) is served from it, so a player that reads
  one title over several connections at once (Native Player reads two neighboring 13 MB pieces side by side)
  shares that connection instead of each request cutting off the one before it;
- a request outside that reach is a seek: it closes the reader (the player has given up on what it was reading)
  and waits until its connection is closed before opening its own;
- the reader stays at most AHEAD past the furthest open request and keeps BEHIND before the earliest, so memory
  stays bounded (and never above KEEP), and the beginning of the file (HEAD) is kept like its end;
- a burst of seeks (requests less than a second apart) waits a moment and only the newest one connects;
- the end of the file is read once, at the player's first index read, and kept in memory: its later index
  reads (one per seek) are answered by coax without touching the provider;
- only explicit byte ranges go to the provider (some CDNs answer 500 to a "last N bytes" range);
- a busy answer right after a reconnect (509 and the like: the panel has not noticed the old connection close
  yet) is retried for a few seconds;
- a tune or recording that finds every line busy stops the play to take its line (Hub.open).

A play is one viewer (client address) playing one title. Viewers that share an address (behind NAT, or a relay)
each get their own play and line for different titles; one title from one address is one play. A viewer who starts
another title takes the line of their own idle play (no request open and none for a second) when the provider has no
free line, so backing out of one movie into another barely waits, and a play in use is never taken. A play that only
read a probe's worth (a media server's ffprobe of a .strm) gives its line to any viewer once it is idle.

A provider that ignores the range and sends the whole file is cut to the range the player asked for (206), except at
the end of a large file, where that would mean reading the whole file first: that answers 502.
"""

import ipaddress
import logging
import re
import socket
import threading
import time

import requests

from app import USER_AGENT

log = logging.getLogger("coax.vod")

TAIL = 4 * 1024 * 1024       # end of the file kept in memory (the player's index reads)
HEAD = 8 * 1024 * 1024       # beginning of the file kept in memory (headers read again while playing on)
AHEAD = 32 * 1024 * 1024     # the reader reads this far past the furthest open request, then waits
JOIN = 24 * 1024 * 1024      # a request starting up to this far past the reader's position waits for it
BEHIND = 4 * 1024 * 1024     # bytes kept before the earliest open request
KEEP = 128 * 1024 * 1024     # most bytes a reader keeps; a request left behind that ends
STOP_HOLD = 15.0             # a play stopped by hand: its viewer's requests for it are refused this long
LINGER = 8.0                 # a play keeps its line this long after its last request ends
BURST = 1.0                  # requests closer together than this are a burst of seeks...
DEBOUNCE = 0.35              # ...and wait this long, so only the newest one connects
RETRY_FOR = 10.0             # keep retrying a busy provider this long
TAKEOVER_WAIT = 3.0          # a viewer's new title waits this long for their old title's connection to close
PROBE = 32 * 1024 * 1024     # a play that sent no more than this is a probe (a media server's ffprobe of a .strm)...
PROBE_IDLE = BURST           # ...and once idle this long, gives its line to any viewer of the provider
OWN_READS = "127.0.0.1"   # coax's own reads of a title (the Plex server probes it through /vod/ on this address)
VIEWER_HEADER = "X-Coax-Viewer"   # coax's own converter names the Plex app it reads for (from OWN_READS only)
STOP_WAIT = 2.5              # a tune taking the line waits at most this long for the movie's connection to go
CLOSE_WAIT = 20.0            # longest wait for an older connection of the play to open or close (slow panels: 5 s)
RESUME = 300.0               # a viewer back on a title this soon after its play ended carries on its time and bytes
TIMEOUT = (5, 30)
CHUNK = 256 * 1024
BUSY = {429, 500, 502, 503, 504, 509, 520, 521, 522, 523, 524}
CONTENT_TYPES = {"mkv": "video/x-matroska", "mp4": "video/mp4", "m4v": "video/mp4", "mov": "video/quicktime",
                 "avi": "video/x-msvideo", "ts": "video/mp2t", "mpg": "video/mpeg", "mpeg": "video/mpeg",
                 "webm": "video/webm", "wmv": "video/x-ms-wmv", "flv": "video/x-flv"}
_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")
_CONTENT_RANGE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+)")


class UpstreamError(Exception):
    def __init__(self, status):
        super().__init__("provider answered %s" % status)
        self.status = status or 502


def parse_range(value):
    """'bytes=100-' -> (100, None); 'bytes=100-199' -> (100, 199); 'bytes=-500' -> (None, 500); else None."""
    match = _RANGE.match((value or "").strip())
    if not match or (not match.group(1) and not match.group(2)):
        return None
    start = int(match.group(1)) if match.group(1) else None
    end = int(match.group(2)) if match.group(2) else None
    if start is not None and end is not None and end < start:
        return None
    return start, end


def viewer_of(handler):
    """The viewer a request plays for: its client address, or, for coax's own reads from this machine (the Plex
    server's converter), the Plex app's address in VIEWER_HEADER, so that viewer's takeover of their own line still
    works. The header is honored only from 127.0.0.1; anyone else's is ignored."""
    address = handler.client_address[0]
    named = (handler.headers.get(VIEWER_HEADER) or "").strip()
    if address == OWN_READS and named:
        try:
            return str(ipaddress.ip_address(named))
        except ValueError:
            pass
    return address


def _window(chunks, start, end):
    """Bytes start..end of a file read from its first byte. Yields empty chunks while skipping, so the caller can
    still stop for a newer seek."""
    pos = 0
    for chunk in chunks:
        lo, hi = max(start - pos, 0), min(end + 1 - pos, len(chunk))
        pos += len(chunk)
        yield chunk[lo:hi] if lo < hi else b""
        if pos > end:
            return


def _hard_close(resp):
    """Close a provider response at once, even while another thread is blocked reading it."""
    try:
        sock = resp.raw._connection.sock   # noqa: SLF001 - urllib3 keeps the socket here
    except AttributeError:
        sock = None
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    try:
        resp.close()
    except Exception:  # noqa: BLE001
        pass


class Reader:
    """The one provider connection of a play, read in order into a window of bytes that every request of the play
    within reach reads from. Guarded by its play's `cond`."""

    def __init__(self, base):
        self.base = base               # file offset of buf[0]
        self.buf = bytearray()
        self.cursors = {}              # open request -> the next byte it sends
        self.hi = base                 # furthest a request has asked for
        self.ready = False             # the provider answered
        self.eof = False
        self.failed = None             # an UpstreamError status, or 502 for a broken read
        self.dead = False              # replaced by a seek, or the play stopped
        self.users = set()             # requests for a piece with an end that this reader serves or will
        self.asked = False             # its provider request is out: where it starts is fixed

    @property
    def pos(self):
        return self.base + len(self.buf)

    def joinable(self, start):
        if self.dead or self.failed is not None:
            return False
        if self.eof:
            return self.base <= start < self.pos
        return self.base <= start <= self.pos + JOIN

    def front(self):
        return max(self.cursors.values(), default=self.hi)

    def trim(self):
        low = min(self.cursors.values(), default=self.hi) - BEHIND
        low = max(low, self.pos - KEEP)
        low = min(low, self.pos)
        if low > self.base:
            del self.buf[:low - self.base]
            self.base = low


class Play:
    """One viewer playing one title from one provider. The title never changes: its size and kept end of file
    belong to it."""

    def __init__(self, plays, client_ip, provider_id, item, name):
        self.plays = plays
        self.client_ip = client_ip
        self.provider_id = provider_id
        self.item = item               # (kind, id, ext)
        self.name = name
        self.hold = None
        self.cond = threading.Condition()
        self.gen = 0                   # bumped by every request that needs the provider; older copies stop
        self.upstream = None           # the one open provider response
        self.opening = False           # a provider connection is being opened
        self.stopped = False
        self.released = False          # the line went back to the hub
        self.active = 0
        self.last_start = 0.0
        self.last_end = time.monotonic()
        self.size = None
        self.tail = None               # (offset, bytes) of the end of the file
        self.head = bytearray()        # the first HEAD bytes, as the reader passes them
        self.reader = None             # the Reader holding the provider connection
        self.serial = 0                # bumped by every request the reader serves; an open-ended one older ends
        self.content_type = None
        self.source = None             # an M3U title's provider address
        self.converting = False        # coax's Plex server converts it for the viewer (read with VIEWER_HEADER)
        self.sent = 0
        self.earlier = 0               # bytes sent by this viewer's earlier plays of the title (see RESUME)
        self.started = time.time()

    def give_back(self):
        """Under `cond`: the hold to hand back to the hub, once, when the play is stopped and its provider connection
        is gone. Whichever thread sees that last releases it, so the line is never free while the panel still has a
        connection of this play."""
        if not self.stopped or self.upstream is not None or self.opening or self.hold is None or self.released:
            return None
        self.released = True
        return self.hold

    def stop(self):
        """End the play: close its provider connection, wait for it to be gone, then give the line back. A
        connection still opening after STOP_WAIT gives the line back itself once it has answered and been closed."""
        with self.cond:
            if self.stopped:
                return
            self.stopped = True
            self.gen += 1
            if self.reader is not None:
                self.reader.dead = True
            self.cond.notify_all()
            if self.upstream is not None:
                _hard_close(self.upstream)
                self.upstream = None   # closed here; the thread serving it may sit in a write to a stalled player
            # A connection still being opened is closed by its opener the moment it answers (it sees `stopped`).
            deadline = time.monotonic() + STOP_WAIT
            while (self.upstream is not None or self.opening) and time.monotonic() < deadline:
                self.cond.wait(0.1)
            hold = self.give_back()
        self.plays.forget(self)
        self.plays.remember(self)
        if hold is not None:
            self.plays.hub.vod_release(hold)
        # coax's own format check of a title (OWN_READS) is reported by the Plex server, not as a play
        log.log(logging.DEBUG if self.client_ip == OWN_READS else logging.INFO,
                "VOD: %s stopped %s (%.0f MB)", self.client_ip, self.name, self.sent / 1e6)


class Plays:
    def __init__(self, hub, get_config, title=None, session=None):
        self.hub = hub
        self.get_config = get_config
        self.title = title or (lambda kind, item_id, provider_id=None: None)
        self.http = session or requests   # no shared pool: an idle kept-alive connection counts at the panel
        self._lock = threading.Lock()
        self._plays = {}               # (client ip, provider id, item) -> Play
        self._refused = {}             # (client ip, provider id, kind, item id) -> until (monotonic): stopped by hand
        self._ended = {}               # (client ip, provider id, item) -> (started, bytes, ended (monotonic))
        self._janitor = None

    # -- bookkeeping ------------------------------------------------------------------------------------------------
    def status(self):
        """The plays holding a line now, for the Status page: each one uses a provider connection like a tune."""
        with self._lock:
            plays = [p for p in self._plays.values() if not p.stopped]
        out = []
        for p in plays:
            hold = p.hold
            if p.name == "%s %s" % (p.item[0], p.item[1]):   # no name when it started: the names may be read now
                p.name = self.title(p.item[0], p.item[1], p.provider_id) or p.name
            out.append({"provider_id": p.provider_id, "provider_name": getattr(hold, "provider_name", "") or "",
                        "line_id": getattr(hold, "line_id", None), "line_name": getattr(hold, "line_name", "") or "",
                        "client_ip": p.client_ip, "name": p.name, "item_id": p.item[1], "kind": "episode" if p.item[0] == "episode" else "movie",
                        "started": p.started, "sent": p.earlier + p.sent, "streaming": p.active > 0,
                        "converting": p.converting})
        out.sort(key=lambda x: x["started"])
        return out

    def stop_idle(self, client_ip, provider_id=None, wait=2.0):
        """Stop a viewer's plays once they have nothing open, at once instead of after LINGER, waiting up to `wait`
        seconds for a request still winding down. For coax's own reads (the Plex facade's ffprobe), whose line the
        viewer's play that follows needs on a one-line provider."""
        deadline = time.monotonic() + wait
        stopped = 0
        while True:
            with self._lock:
                mine = [p for (ip, pid, _i), p in self._plays.items()
                        if ip == client_ip and (provider_id is None or pid == provider_id) and not p.stopped]
            for play in mine:
                if play.active == 0:
                    play.stop()
                    stopped += 1
            if all(p.stopped for p in mine) or time.monotonic() > deadline:
                return stopped
            time.sleep(0.05)

    def stop_viewer(self, client_ip, files=None):
        """End every play of this viewer now, even one with a connection open (a paused player that keeps its
        connection holds the provider line otherwise). The player asks again from where it is when it plays on.
        `files`, [(provider id, "m" or "e", item id)], limits it to those: another title at this address may be
        another app's."""
        only = None if files is None else {(pid, "episode" if kind in ("e", "episode") else "movie", str(item_id))
                                           for pid, kind, item_id in files}
        with self._lock:
            mine = [p for (ip, pid, item), p in self._plays.items() if ip == client_ip and not p.stopped
                    and (only is None or (pid, item[0], item[1]) in only)]
        for play in mine:
            play.stop()
        return len(mine)

    def stop_title(self, client_ip, provider_id, kind, item_id, hold=STOP_HOLD):
        """End a viewer's play of one title now (the Status page's Stop button). For `hold` seconds that viewer's
        requests for it are refused, so a player that reconnects on its own does not take the line straight back.
        Returns how many plays were stopped."""
        kind = "episode" if kind in ("e", "episode") else "movie"
        with self._lock:
            self._refused[(client_ip, provider_id, kind, str(item_id))] = time.monotonic() + hold
            mine = [p for (ip, pid, item), p in self._plays.items()
                    if ip == client_ip and pid == provider_id and item[0] == kind and item[1] == str(item_id)
                    and not p.stopped]
        for play in mine:
            play.stop()
        return len(mine)

    def _was_stopped(self, client_ip, provider_id, item):
        key = (client_ip, provider_id, item[0], item[1])
        with self._lock:
            until = self._refused.get(key)
            if until is not None and time.monotonic() >= until:
                del self._refused[key]
                until = None
        return until is not None

    def remember(self, play):
        """A play that ended: a player that reads ahead in bursts (Native Player) lets its play end between them, so
        the next play of the title by the same viewer soon after carries on its start time and bytes on the Status
        page instead of starting from nothing."""
        key = (play.client_ip, play.provider_id, play.item)
        now = time.monotonic()
        with self._lock:
            for old in [k for k, v in self._ended.items() if now - v[2] > RESUME]:
                del self._ended[old]
            self._ended[key] = (play.started, play.earlier + play.sent, now)

    def forget(self, play):
        key = (play.client_ip, play.provider_id, play.item)
        with self._lock:
            if self._plays.get(key) is play:
                del self._plays[key]

    def _sweep(self):
        while True:
            time.sleep(1.0)
            now = time.monotonic()
            with self._lock:
                idle = [p for p in self._plays.values() if p.active == 0 and now - p.last_end > LINGER]
            for play in idle:
                play.stop()

    def _play_for(self, client_ip, provider, item, title=None):
        kind, item_id, _ext = item
        key = (client_ip, provider["id"], item)
        with self._lock:
            if self._janitor is None:
                self._janitor = threading.Thread(target=self._sweep, name="vod-janitor", daemon=True)
                self._janitor.start()
            play = self._plays.get(key)
            if play is not None and not play.stopped:
                return play
        name = title or self.title(kind, item_id, provider["id"]) or ("%s %s" % (kind, item_id))
        play = Play(self, client_ip, provider["id"], item, name)
        with self._lock:
            ended = self._ended.get(key)
        if ended is not None and time.monotonic() - ended[2] <= RESUME:
            play.started, play.earlier = ended[0], ended[1]
        hold = self.hub.vod_hold(provider["id"], "VOD: " + name, play.stop) if self.hub else None
        if hold is None:
            # No free line: this viewer's own play of another title gives its line up once it is idle (nothing
            # open). The player closes the old title's connection as it starts the new one, so wait a moment for it.
            # coax's own reads (the Plex server's probe of a title, from this machine) always give way to a viewer
            # and never take a viewer's line.
            # A media server's probe from its own address (Jellyfin, Emby) gives way to the client's play that follows.
            deadline = time.monotonic() + TAKEOVER_WAIT
            while hold is None:
                with self._lock:
                    same = self._plays.get(key)
                    if same is not None and not same.stopped:   # another request of this title got the line
                        return same
                    mine = [p for (ip, pid, _i), p in self._plays.items()
                            if (ip == client_ip or (client_ip != OWN_READS and (ip == OWN_READS or p.sent <= PROBE)))
                            and pid == provider["id"] and not p.stopped]
                # A viewer's own plays give way only once idle: nothing open and no request for BURST. A new play
                # whose first request has not started yet, or a player between two reads, is not idle; neither is
                # someone else at the same address in the middle of another title. coax's probe gives way at once;
                # another address's probe (a media server's ffprobe) once it has been idle PROBE_IDLE.
                now = time.monotonic()
                idle = [p for p in mine
                        if (p.active == 0 and now - p.last_end >= (BURST if p.client_ip == client_ip else PROBE_IDLE))
                        or (p.client_ip == OWN_READS and client_ip != OWN_READS)]
                for old in idle:
                    log.info("VOD: %s moved on from %s to %s", client_ip, old.name, name)
                    old.stop()
                    hold = self.hub.vod_hold(provider["id"], "VOD: " + name, play.stop)
                    if hold is not None:
                        break
                if hold is None and not idle:   # a line given back meanwhile (the old title's linger ran out)
                    hold = self.hub.vod_hold(provider["id"], "VOD: " + name, play.stop)
                if hold is not None or not mine or time.monotonic() > deadline:
                    break
                time.sleep(0.1)
        if hold is None:
            return None
        with self._lock:
            other = self._plays.get(key)
            if other is not None and not other.stopped:   # a second request for it got there first
                self.hub.vod_release(hold)
                return other
            with play.cond:
                play.hold = hold
                freed = play.give_back()
            if freed is None:
                self._plays[key] = play
        if freed is not None:   # a tune's eviction stopped it before it had its hold: the line goes back now
            self.hub.vod_release(freed)
            return None
        log.log(logging.DEBUG if client_ip == OWN_READS else logging.INFO,
                "VOD: %s playing %s on %s / %s", client_ip, name, hold.provider_name, hold.line_name)
        return play

    # -- the provider -----------------------------------------------------------------------------------------------
    def _url(self, provider, play):
        try:
            return self._address(provider, play)
        except UpstreamError:
            raise
        except Exception as exc:  # noqa: BLE001 - a bad line rewrite or the like: a clean 502, not a traceback
            log.warning("VOD: no provider address for %s: %s", play.name, exc)
            raise UpstreamError(502)

    def _address(self, provider, play):
        kind, item_id, ext = play.item
        line = play.hold.line
        if (provider.get("type") or "xtream").lower() == "m3u":
            from app.providers import m3u, vod
            if play.source is None:   # once per title: the M3U address is in the VOD list, read from disk
                found = vod.find(provider["id"], kind, item_id)
                if not found or not found.get("url"):
                    raise UpstreamError(404)
                play.source = found["url"]
            return m3u.apply_line_rewrite(play.source, line)
        from app.providers import xtream
        return xtream.vod_url(provider, line, kind, item_id, ext)

    def _open(self, play, my, url, range_header):
        """One provider request; busy answers are retried for a few seconds. Raises UpstreamError."""
        deadline = time.monotonic() + RETRY_FOR
        delay = 0.5
        while True:
            status = None
            headers = {"User-Agent": USER_AGENT}
            if range_header:
                headers["Range"] = range_header
            try:
                resp = self.http.get(url, headers=headers, stream=True, timeout=TIMEOUT)
            except requests.RequestException:
                status = 502
            else:
                if resp.status_code < 400 or resp.status_code == 416:
                    return resp
                status = resp.status_code
                _hard_close(resp)
                if status not in BUSY:
                    raise UpstreamError(status)
            if time.monotonic() + delay > deadline or play.gen != my or play.stopped:
                raise UpstreamError(status)
            time.sleep(delay)
            delay = min(delay * 2, 2.0)

    def _note(self, play, resp):
        """Learn the file's size and type from a provider answer."""
        match = _CONTENT_RANGE.search(resp.headers.get("Content-Range") or "")
        if match:
            play.size = int(match.group(3))
        elif resp.status_code == 200 and resp.headers.get("Content-Length", "").isdigit():
            play.size = int(resp.headers["Content-Length"])
        play.content_type = play.content_type or resp.headers.get("Content-Type")
        return match

    def _learn_size(self, play, my, url):
        """One byte, for the size. Only explicit ranges go to the provider: some CDNs answer 500 to bytes=-N."""
        resp = self._open(play, my, url, "bytes=0-0")
        try:
            self._note(play, resp)
        finally:
            _hard_close(resp)

    def _fetch_tail(self, play, my, url):
        """Read the end of the file once and keep it: the player's index reads come back to it on every seek."""
        start = max(play.size - TAIL, 0)
        resp = self._open(play, my, url, "bytes=%d-%d" % (start, play.size - 1))
        try:
            match = self._note(play, resp)
            if resp.status_code == 200 and not match and start > 0:
                # the provider ignores ranges: reaching the index would mean reading the whole file first
                raise UpstreamError(502)
            if resp.status_code == 200 and not match and start == 0:   # a small file, sent whole: keep it all
                body = resp.content
                if len(body) == play.size:
                    play.tail = (0, body)
            elif match and int(match.group(1)) == start and int(match.group(2)) - start < 2 * TAIL:
                body = resp.content
                if len(body) == int(match.group(2)) - start + 1:
                    play.tail = (start, body)
        finally:
            _hard_close(resp)

    # -- one request ------------------------------------------------------------------------------------------------
    def serve(self, handler, provider_id, kind, item_id, ext, title=None):
        cfg = self.get_config() or {}
        provider = next((p for p in cfg.get("providers") or [] if p.get("id") == provider_id), None)
        if provider is None:
            return handler.send_error(404, "unknown provider")
        if provider.get("enabled", True) is False:
            return handler.send_error(503, "provider is switched off")
        item = ("episode" if kind == "e" else "movie", str(item_id), (ext or "mp4").lower())
        viewer = viewer_of(handler)
        if self._was_stopped(viewer, provider_id, item):
            return handler.send_error(410, "stopped from coax's Status page")
        play = self._play_for(viewer, provider, item, title)
        if play is None:
            return handler.send_error(503, "no free provider line")
        if viewer != handler.client_address[0]:
            play.converting = True   # coax's converter reads it for this viewer: the viewer gets it converted
        head = handler.command == "HEAD"
        wanted = parse_range(handler.headers.get("Range"))
        with play.cond:
            play.active += 1
        try:
            self._serve(handler, provider, play, item, head, wanted)
        finally:
            with play.cond:
                self._attach(handler, None)
                play.active -= 1
                play.last_end = time.monotonic()
                play.cond.notify_all()

    def _from_tail(self, play, wanted):
        """(start, end) of the bytes to answer from the kept end of the file, or None."""
        if play.tail is None or play.size is None or wanted is None:
            return None
        start, end = wanted
        if start is None:
            start, end = max(play.size - end, 0), play.size - 1
        end = play.size - 1 if end is None else min(end, play.size - 1)
        if play.tail[0] <= start <= end:
            return start, end
        return None

    def _from_head(self, play, wanted):
        """(start, end) of a closed range wholly within the kept beginning of the file, or None."""
        if play.size is None or wanted is None or wanted[0] is None or wanted[1] is None:
            return None
        start, end = wanted[0], min(wanted[1], play.size - 1)
        with play.cond:
            if start <= end < len(play.head):
                return start, end
        return None

    def _send_head(self, handler, status, play, length, content_range=None):
        handler.send_response(status)
        handler.send_header("Content-Type", play.content_type or CONTENT_TYPES.get(play.item[2], "application/octet-stream"))
        if length is not None:
            handler.send_header("Content-Length", str(length))
        if content_range:
            handler.send_header("Content-Range", content_range)
        handler.send_header("Accept-Ranges", "bytes")
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()

    def _serve(self, handler, provider, play, item, head, wanted):
        handler.close_connection = True
        span = self._from_tail(play, wanted)
        if span is not None:   # an index read: from memory, the provider connection carries on
            start, end = span
            self._send_head(handler, 206, play, end - start + 1, "bytes %d-%d/%d" % (start, end, play.size))
            if not head:
                offset = play.tail[0]
                handler.wfile.write(play.tail[1][start - offset:end - offset + 1])
            return
        span = self._from_head(play, wanted)
        if span is not None:   # the beginning read again: from memory too
            start, end = span
            self._send_head(handler, 206, play, end - start + 1, "bytes %d-%d/%d" % (start, end, play.size))
            if not head:
                with play.cond:
                    body = bytes(play.head[start:end + 1])
                handler.wfile.write(body)
            return
        if head and play.size is not None:
            return self._send_head(handler, 200, play, play.size)

        start = 0 if wanted is None else wanted[0]
        closed = not head and wanted is not None and wanted[0] is not None and wanted[1] is not None
        joined = None
        wait_until = time.monotonic() + CLOSE_WAIT
        with play.cond:
            # Joining and seeking are decided under one lock, so two pieces asked for at once never both seek.
            while True:
                current = play.reader
                # An index read near the end goes to the kept end of the file (read once), never to the reader.
                index_read = start is not None and play.size is not None and start >= play.size - TAIL
                if not head and start is not None and not index_read and current is not None \
                        and current.joinable(start):
                    joined = current   # bytes the reader holds or reaches soon: no new provider connection
                    break
                if not head and start is not None and not index_read and current is not None \
                        and not current.asked and not current.dead and start < current.base <= start + JOIN:
                    current.base = current.hi = start   # pieces asked for out of order: start the reader earlier
                    joined = current
                    break
                # A piece with an end waits its turn while the reader serves other such pieces: Native Player asks
                # for several far-apart pieces at once, and each read in turn beats each seek cutting the others.
                busy = play.opening or (current is not None and current.users and not current.dead
                                        and current.failed is None)
                if closed and busy and not play.stopped and time.monotonic() < wait_until:
                    play.cond.wait(0.2)
                    continue
                break
            if joined is not None:
                if closed:
                    self._attach(handler, joined)
            else:
                play.gen += 1
                my = play.gen
                now = time.monotonic()
                burst = now - play.last_start < BURST
                play.last_start = now
                if play.reader is not None:   # a seek: the reader's requests end, the player has moved on
                    play.reader.dead = True
                    play.reader = None
                begin = None                   # where this request's reader starts reading
                if not head:
                    if wanted is None:
                        begin = 0
                    elif wanted[0] is not None:
                        begin = wanted[0]
                    elif play.size is not None:
                        begin = max(play.size - wanted[1], 0)
                index = begin is not None and wanted is not None and play.size is not None and play.tail is None \
                    and begin >= play.size - TAIL
                # The reader exists from now on, so the player's next piece joins it instead of seeking over this one
                # while this one still waits out a burst or the old connection's close.
                reader = Reader(begin) if begin is not None and not index else None
                play.reader = reader
                if closed and reader is not None:
                    self._attach(handler, reader)
                if play.upstream is not None:
                    # The player has moved on from it. Once its socket is shut the panel has no connection of it, so the
                    # new request may open its own at once: the old request's thread can stay blocked writing to a
                    # player that is not reading (Infuse reads the end of the file while its first read is still open),
                    # and waiting for that thread meant a 503 and a retry loop.
                    _hard_close(play.upstream)
                    play.upstream = None
                    play.cond.notify_all()
        if joined is not None:
            return self._send_from(handler, play, joined, wanted)
        if burst and not closed:   # a burst of seeks: only the newest connects (pieces with an end take turns)
            time.sleep(DEBOUNCE)
            if play.stopped:
                return handler.send_error(503, "play stopped")
            if play.gen != my:   # a newer request opened its own reader: carry on with it if it reaches this one
                return self._superseded(handler, provider, play, item, head, wanted, start)
        with play.cond:
            deadline = time.monotonic() + CLOSE_WAIT
            while (play.upstream is not None or play.opening) and play.gen == my and time.monotonic() < deadline:
                play.cond.wait(0.2)
            if play.stopped:
                return handler.send_error(503, "play stopped")
            if play.gen != my:
                rejoin = True
            elif play.upstream is not None or play.opening:
                if reader is not None and play.reader is reader:
                    reader.dead = True
                    play.reader = None
                    play.cond.notify_all()
                return handler.send_error(503, "provider connection still closing")
            else:
                rejoin = False
                play.opening = True
        if rejoin:
            return self._superseded(handler, provider, play, item, head, wanted, start)
        resp = span = None
        try:
            url = self._url(provider, play)
            if play.size is None and (head or (wanted is not None and wanted[0] is None)):
                self._learn_size(play, my, url)
            if head:
                pass
            elif play.size is not None and wanted is not None and play.tail is None \
                    and (play.size - (wanted[1] or 0) if wanted[0] is None else wanted[0]) >= play.size - TAIL:
                self._fetch_tail(play, my, url)
                span = self._from_tail(play, wanted)
            if not head and span is None and play.gen == my and not play.stopped:
                if begin is None and wanted is not None and wanted[0] is None and play.size is not None:
                    begin = max(play.size - wanted[1], 0)   # the size was learned just now
                if begin is None:   # last bytes of a file of unknown size: ask as the player did
                    resp = self._open(play, my, url, handler.headers.get("Range"))
                else:
                    if reader is None:   # an index read the kept end could not answer: read it in order
                        reader = Reader(begin)
                        with play.cond:
                            if play.gen == my:
                                play.reader = reader
                    with play.cond:
                        reader.asked = True
                        begin = reader.base   # an earlier piece may have moved it back
                    resp = self._open(play, my, url, "bytes=%d-" % begin)
        except UpstreamError as exc:
            log.warning("VOD: %s: %s", play.name, exc)
            if reader is not None:
                with play.cond:
                    reader.failed = exc.status
                    play.cond.notify_all()
            return handler.send_error(exc.status if exc.status < 500 else 502, "provider error")
        finally:
            pump = False
            with play.cond:
                if play.opening:
                    play.opening = False
                    if resp is not None and play.gen == my and not play.stopped \
                            and (reader is None or play.reader is reader):
                        play.upstream = resp
                        pump = reader is not None
                    elif resp is not None:
                        _hard_close(resp)
                        resp = None
                if reader is not None and not pump:
                    reader.dead = True
                hold = play.give_back()
                play.cond.notify_all()
            if hold is not None:
                self.hub.vod_release(hold)
        if pump:
            self._note(play, resp)
            with play.cond:
                reader.ready = True
                play.cond.notify_all()
            threading.Thread(target=self._pump, args=(play, reader, resp), name="vod-reader", daemon=True).start()
            return self._send_from(handler, play, reader, wanted)
        if head and resp is None:
            return self._send_head(handler, 200, play, play.size)   # without a length when the provider gave none
        if span is not None:
            return self._serve(handler, provider, play, item, head, wanted)   # now from memory
        if resp is None:
            if play.stopped:
                return handler.send_error(503, "play stopped")
            return self._superseded(handler, provider, play, item, head, wanted, start)
        try:
            match = self._note(play, resp)
            status, headers, window = resp.status_code, requests.structures.CaseInsensitiveDict(resp.headers), None
            if status == 200 and wanted is not None and not match and play.size is not None:
                # the provider ignored the range and sent the whole file: skip to what the player asked for
                start, end = wanted
                if start is None:
                    start, end = max(play.size - end, 0), play.size - 1
                end = play.size - 1 if end is None else min(end, play.size - 1)
                if start > end:
                    handler.send_response(416)
                    handler.send_header("Content-Range", "bytes */%d" % play.size)
                    handler.send_header("Content-Length", "0")
                    handler.end_headers()
                    return
                status, window = 206, (start, end)
                headers["Content-Length"] = str(end - start + 1)
                headers["Content-Range"] = "bytes %d-%d/%d" % (start, end, play.size)
            handler.send_response(status)
            handler.send_header("Content-Type", headers.get("Content-Type") or play.content_type
                                or CONTENT_TYPES.get(item[2], "application/octet-stream"))
            for key in ("Content-Length", "Content-Range", "Last-Modified"):
                if headers.get(key):
                    handler.send_header(key, headers[key])
            handler.send_header("Accept-Ranges", "bytes")
            handler.send_header("Cache-Control", "no-store")
            handler.end_headers()
            if head:
                return
            chunks = resp.iter_content(CHUNK)
            for chunk in (_window(chunks, *window) if window else chunks):
                if play.gen != my or play.stopped:
                    break
                if chunk:
                    handler.wfile.write(chunk)
                    play.sent += len(chunk)
        except Exception:  # noqa: BLE001 - the player went away, or this connection was closed for a newer one
            pass             # (urllib3 raises odd errors when another thread closes the response mid-read)
        finally:
            _hard_close(resp)
            with play.cond:
                if play.upstream is resp:
                    play.upstream = None
                hold = play.give_back()
                play.cond.notify_all()
            if hold is not None:
                self.hub.vod_release(hold)

    # -- the shared reader ------------------------------------------------------------------------------------------
    def _pump(self, play, reader, resp):
        """Read the provider connection in order into the reader, staying at most AHEAD past the furthest request."""
        match = _CONTENT_RANGE.search(resp.headers.get("Content-Range") or "")
        offset = int(match.group(1)) if match else 0   # a provider that ignores ranges sends from byte 0
        try:
            for chunk in resp.iter_content(CHUNK):
                if not chunk:
                    continue
                with play.cond:
                    if reader.dead:
                        break
                    at = reader.pos
                    if offset + len(chunk) <= at:   # before what was asked for (a provider ignoring ranges)
                        offset += len(chunk)
                        continue
                    if offset > at:   # the provider started past what was asked for: never send wrong bytes
                        reader.failed = 502
                        break
                    piece = chunk[at - offset:] if offset < at else chunk
                    offset += len(chunk)
                    have = len(play.head)
                    if have < HEAD and at <= have < at + len(piece):
                        play.head += piece[have - at:HEAD - at]
                    reader.buf += piece
                    reader.trim()
                    play.cond.notify_all()
                    while not reader.dead and reader.pos - reader.front() >= AHEAD:
                        play.cond.wait(1.0)
                    if reader.dead:
                        break
            else:
                with play.cond:
                    reader.eof = True
        except Exception:  # noqa: BLE001 - closed for a seek or a stop, or the provider dropped it
            with play.cond:
                if not reader.dead:
                    reader.failed = 502
        finally:
            _hard_close(resp)
            with play.cond:
                if play.upstream is resp:
                    play.upstream = None
                if reader.failed is not None and play.reader is reader:
                    play.reader = None
                hold = play.give_back()
                play.cond.notify_all()
            if hold is not None:
                self.hub.vod_release(hold)

    @staticmethod
    def _attach(handler, reader):
        """Under the play's `cond`: count `handler` among the users of `reader` (None: of no reader)."""
        old = getattr(handler, "_coax_reader", None)
        if old is not None and old is not reader:
            old.users.discard(id(handler))
        if reader is not None:
            reader.users.add(id(handler))
        try:
            handler._coax_reader = reader
        except AttributeError:
            pass

    def _superseded(self, handler, provider, play, item, head, wanted, start):
        """A request whose reader a newer request replaced. A piece with an end is still wanted (the player asked
        for several at once): it asks again, a few times at most. Anything else carries on with the newer reader if
        that reaches it, or ends as an abandoned seek."""
        if not head and wanted is not None and wanted[0] is not None and wanted[1] is not None and not play.stopped:
            tries = getattr(handler, "_coax_tries", 0)
            if tries < 8:
                try:
                    handler._coax_tries = tries + 1
                except AttributeError:
                    pass
                return self._serve(handler, provider, play, item, head, wanted)
        return self._rejoin(handler, play, None if head else start, wanted)

    def _rejoin(self, handler, play, start, wanted):
        """A request whose own reader was replaced by a newer request's: served by the play's reader when that one
        reaches it (pieces asked for out of order), else dropped as an abandoned seek."""
        with play.cond:
            reader = play.reader
            ok = start is not None and reader is not None and reader.joinable(start)
        if ok:
            return self._send_from(handler, play, reader, wanted)
        return None

    @staticmethod
    def _successor(play, reader, offset):
        """Under `cond`: the play's newer reader when `reader` was replaced and the newer one reaches `offset`."""
        newer = play.reader
        if newer is not None and newer is not reader and newer.joinable(offset):
            return newer
        return None

    def _send_from(self, handler, play, reader, wanted):
        """Answer one request from the play's reader: the bytes it asked for as the reader brings them in. A reader
        replaced while the request runs hands the request to its successor when that one reaches it."""
        if wanted is None:
            start, last = 0, None
        elif wanted[0] is None:
            start, last = (max(play.size - wanted[1], 0) if play.size is not None else None), None
        else:
            start, last = wanted
        closed = last is not None
        deadline = time.monotonic() + RETRY_FOR + CLOSE_WAIT
        with play.cond:
            if closed:
                self._attach(handler, reader)
            while not play.stopped and time.monotonic() < deadline:
                if reader.dead or reader.failed is not None:
                    newer = self._successor(play, reader, start) if start is not None else None
                    if newer is None:
                        break
                    reader = newer
                    if closed:
                        self._attach(handler, reader)
                    continue
                if reader.ready:
                    break
                play.cond.wait(0.2)
            ready = reader.ready and not reader.dead and reader.failed is None and not play.stopped
            failed = reader.failed
        if not ready:
            if play.stopped:
                return handler.send_error(503, "play stopped")
            if failed is not None:
                return handler.send_error(failed if failed < 500 else 502, "provider error")
            return handler.send_error(503, "provider connection replaced")
        # A read to the end of the file (bytes=N-, as Infuse and Plex ask) is given up by its player when the next
        # one comes: it ends then, as it did when each request had its own connection. Pieces with an end (Native
        # Player) run side by side.
        open_ended = last is None
        size = play.size
        if start is None:
            start = max(size - wanted[1], 0)
        if size is not None:
            if start >= size:
                handler.send_response(416)
                handler.send_header("Content-Range", "bytes */%d" % size)
                handler.send_header("Content-Length", "0")
                handler.end_headers()
                return
            last = size - 1 if last is None else min(last, size - 1)
            if wanted is None:
                self._send_head(handler, 200, play, size)
            else:
                self._send_head(handler, 206, play, last - start + 1, "bytes %d-%d/%d" % (start, last, size))
        else:
            self._send_head(handler, 206 if wanted is not None else 200, play, None)
        token = object()
        cur = start
        with play.cond:
            reader.cursors[token] = cur
            reader.hi = max(reader.hi, cur)
            play.serial += 1
            mine = play.serial
            play.cond.notify_all()
        try:
            while last is None or cur <= last:
                with play.cond:
                    data = None
                    while not play.stopped and not (open_ended and play.serial != mine):
                        if reader.dead or cur < reader.base:
                            newer = self._successor(play, reader, cur)
                            if newer is None:
                                break
                            reader.cursors.pop(token, None)
                            reader = newer
                            if not open_ended:
                                self._attach(handler, reader)
                            reader.cursors[token] = cur
                            reader.hi = max(reader.hi, cur)
                            play.cond.notify_all()
                            continue
                        if reader.pos > cur:
                            stop = reader.pos if last is None else min(reader.pos, last + 1)
                            stop = min(stop, cur + CHUNK)
                            data = bytes(reader.buf[cur - reader.base:stop - reader.base])
                            break
                        if reader.eof or reader.failed is not None:
                            break
                        play.cond.wait(1.0)
                if not data:
                    break
                handler.wfile.write(data)
                play.sent += len(data)
                cur += len(data)
                with play.cond:
                    reader.cursors[token] = cur
                    reader.hi = max(reader.hi, cur)
                    play.cond.notify_all()
        except Exception:  # noqa: BLE001 - the player went away
            pass
        finally:
            with play.cond:
                reader.cursors.pop(token, None)
                play.cond.notify_all()
