"""Plays a provider's movie or episode for Channels DVR: /vod/<provider>/<m|e>/<id>.<ext>, bytes as they are.

No transcoding: a file downloads many times faster than it plays (about 20x through the owner's VPN), so the
player keeps its own buffer, and the formats (4K, HEVC, Dolby Vision, Atmos in MKV) are the player's business.

A player opens several connections to coax for one play: at the start it reads the beginning, then the index at
the end of the file (MKV cues, MP4 moov), then the beginning again; a fast forward is a burst of a dozen seeks
in a few seconds, up to three open at once. The provider must never see more than one connection per play, or a
one-connection line answers 509 and a recording on the line can die. So, per play (one viewer, one provider):

- the play holds one line slot in the hub (Hub.vod_hold), like a tune, for as long as it lasts and a few seconds
  after its last request, so a seek never loses the line to someone else between two requests;
- every request of the play (a player can have several open at once: Native Player reads two neighbouring pieces
  side by side and small reads all over the file for seeks and scrub pictures) registers the bytes it wants, and
  each request is answered on its own, as a server with the file on its disk would;
- the play's fetcher (Plays._fetch) holds the one provider connection and moves it to whichever request comes
  next: small reads and playback take turns when both wait (Plays._pick). A playback piece is never cut off for a
  small read: the connection fetches the small read and comes back to the very byte the piece had reached. Bytes go to every request waiting at the connection's
  position, so neighbouring pieces share one read;
- a piece is brought in whole (up to PIECE_HOLD) even while its player takes it slowly, and a read to the end of
  the file is brought in well ahead of its player: enough video to outlast the provider's longest recent silence
  several times over, with headroom (Plays.ahead_for), since storage servers often send in bursts with silences
  between them. Memory is bounded per request and per play (Play.hold_limit), and nothing is kept on disk;
- a newer read to the end of the file ends an older one (Infuse and Plex give up a read when they ask for another);
- the end of the file is read once, at the player's first index read to the end of the file, and kept in memory: its
  later index reads (one per seek) are answered by coax without touching the provider. The beginning (HEAD) is kept
  likewise;
- only explicit byte ranges go to the provider (some CDNs answer 500 to a "last N bytes" range);
- a busy answer right after a reconnect (509 and the like: the panel has not noticed the old connection close
  yet) is retried for a few seconds;
- a tune or recording that finds every line busy stops the play to take its line (Hub.open).

One rule for every player: a play holds its line while the provider may be needed, and gives it back a while after
nothing wants bytes from it (LINGER, LINGER_READING), even with a request still open, so a pause frees the line with no
report from the player (which no player is obliged to send). The next read takes a line again. Nothing here depends on
which player it is, only on what the reads and the app's own reports show.

A play is one viewer (client address) playing one title. Viewers that share an address (behind NAT, or a relay)
each get their own play and line for different titles; one title from one address is one play. A viewer who starts
another title takes the line of their own idle play (no request open and none for a second) when the provider has no
free line, so backing out of one movie into another barely waits, and a play in use is never taken. A play that only
read a probe's worth (a media server's ffprobe of a .strm) gives its line to any viewer once it is idle.

A provider that ignores the range and sends the whole file is read from its start up to the bytes asked for.
"""

import fcntl
import ipaddress
import logging
import re
import select
import socket
import ssl
import struct
import termios
import threading
import time

import requests

from app import USER_AGENT

log = logging.getLogger("coax.vod")

TAIL = 4 * 1024 * 1024       # end of the file kept in memory (the player's index reads)
HEAD = 8 * 1024 * 1024       # beginning of the file kept in memory (headers read again while playing on)
# Read-ahead for a read to the end of the file, sized per play in seconds of video (Plays.ahead_for):
#   seconds = max(COVER_MIN, SILENCE_FACTOR x the longest silence the provider sent lately) x HEADROOM
#   bytes   = seconds x the title's bitrate, never under AHEAD_MIN nor over AHEAD_MAX
# A provider's storage servers can send in bursts with silences of 5 to 30 s between them. The bank filled during a
# burst must outlast the silence that follows, or the player starves. Memory is spent on purpose: a freeze is worse.
AHEAD_MIN = 256 * 1024 * 1024   # never less (played a provider with 5 to 13 s silences smoothly)
AHEAD_MAX = 2048 * 1024 * 1024  # never more for one play
COVER_MIN = 120.0               # seconds of video banked at least
SILENCE_FACTOR = 4.0            # ...and four times the longest silence seen from the provider in SILENCE_WINDOW
HEADROOM = 1.5                  # ...then half as much again on top
SILENCE_WINDOW = 1800.0         # silences this old no longer count (the provider behaves again: the bank shrinks)
SILENCE_MIN = 1.0               # a wait for the provider's next bytes shorter than this is not a silence
GUESS_RATE = 25e6 / 8           # bytes a second when the title's bitrate is not known yet (a high-bitrate title)
LOW_SECONDS = 10.0              # a read with less than this much video banked is running dry: it gets the connection
LOW_MIN = 8 * 1024 * 1024       # ...and never less than this many bytes
AHEAD_RECHECK = 5.0             # seconds a play's read-ahead size is kept before it is worked out again
PIECE_HOLD = 48 * 1024 * 1024   # a piece with an end is brought in whole (up to this): its player takes it slowly,
                                # as it plays, while the connection moves on to other reads
PLAY_HOLD = 512 * 1024 * 1024  # the least one play may keep in memory for its players (its own limit is its read-ahead
                                # plus two pieces, Play.hold_limit): past that the read its player has
AGGREGATE_HOLD = 2 * 1024 * 1024 * 1024   # across all concurrent plays: hold_limit/ahead_for divide it by the play count
MAX_WANTS = 64                            # concurrent reads one play serves at once; beyond it a new read ends at once (its player asks again)
STALE_READ = 5.0                # stopped taking longest (this long at least) is given up, and it asks again if it cares
JOIN = 24 * 1024 * 1024      # the connection reads on (rather than moving) to a read starting this far ahead of it
READ_THROUGH = 64 * 1024 * 1024   # a provider that ignores byte ranges is read from its start up to this far, no more
SMALL_PIECE = 2 * 1024 * 1024   # a piece with an end smaller than this, past the start: a seek's or a scrub
                                # picture's read. The connection takes turns between those and playback, when both wait:
SMALL_SLICE = 1.0            # small reads go on this long (the one under way finishes), about one move and read...
BIG_SLICE = 4.0              # ...then playback this long, enough for a 34 MB piece at the provider's usual speed
OPEN_TRIES = 3               # a read the provider fails this many times running is answered with the error
STOP_HOLD = 15.0             # a play stopped by hand: its viewer's requests for it are refused this long
# The one rule for every player, with no player named: a play holds its line while the provider may be needed. How long
# after nothing has wanted bytes from it depends only on what is known, never on which player it is:
LINGER = 8.0                 # the app says it paused, coax's converter reads it, or it has read no more than a probe's worth
LINGER_READING = 45.0        # no word from the app and it is really playing: players buffer ahead and read every 30 s
                             # or so. On a one-line provider someone else must not get the line in such a gap: the
                             # viewer's picture would stop when its buffer runs out. A pause then frees it this long
                             # after the reads stop, with no report (no player is obliged to send one).
BURST = 1.0                  # a viewer's own play idle this long gives its line to their next title
RETRY_FOR = 10.0             # keep retrying a busy provider this long
TAKEOVER_WAIT = 3.0          # a viewer's new title waits this long for their old title's connection to close
PROBE_PIECE = 4 * 1024 * 1024   # a piece with an end larger than this is a player reading ahead, not a probe
PROBE = 32 * 1024 * 1024     # a play that sent no more than this is a probe (a media server's ffprobe of a .strm)...
PROBE_IDLE = BURST           # ...and once idle this long, gives its line to any viewer of the provider
OWN_READS = "127.0.0.1"   # coax's own reads of a title (the Plex server probes it through /vod/ on this address)
VIEWER_HEADER = "X-Coax-Viewer"   # coax's own converter names the Plex app it reads for (from OWN_READS only)
STOP_WAIT = 2.5              # a tune taking the line waits at most this long for the movie's connection to go
CLOSE_WAIT = 20.0            # longest wait for an older connection of the play to open or close (slow panels: 5 s)
LEFT_FOR = 120.0             # a title its viewer left (stopped, or another title) refuses their stray reads this long
STRAY_WAIT = 4.0             # a read that looks stray, of a title with no play, waits this long for the player's real
                             # open before it may take a line (Native Player: about a second ahead of the open, up to
                             # about 3 s when the Plex app first reads a title it has not played)
STRAY_STATUS = 410           # what a stray read is answered (gone: the player left this title, nothing to retry)
RESUME = 300.0               # a viewer back on a title this soon after its play ended carries on its time and bytes
REFILL_FOR = 1800.0          # a title really played in pieces, its play ended by the linger with no stop report: its
                             # next piece this soon after is a refill, not a stray (it buffers minutes between refills)
TIMEOUT = (5, 30)            # connect, read: a provider connection that sends nothing for 30 s is dead and reopened
                             # at the same byte. A slow one is left alone: the player buffers, like reading any file.
CHUNK = 256 * 1024
KEPT_STEPS = 6               # ...and no more of them than this for one title (the nearest to the file)
KEEP_STEPS = 6 * 3600.0      # a title's kept provider addresses (Plays._reopen) are tried this long, then asked anew
SEND_WAIT = 1.0              # a write to a player that is not taking bytes looks this often whether its read ended
QUIET_MOVE = 1.0             # the connection has sent nothing this long, no player is waiting on its next bytes, and a
                             # read elsewhere waits with nothing: it moves now, not when the silence ends
TAKING = 3.0                 # a player that took bytes of a read this lately is reading it (a slow one: a chunk a second)
# Retry temporary timeouts/rate limits, server errors and Cloudflare origin errors; 525/526/530 are
# usually configuration faults that will not clear within seconds.
BUSY = {408, 425, 429, 500, 502, 503, 504, 509, 520, 521, 522, 523, 524}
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


def _player_gone(handler):
    """True when the player has closed this request (it gave the read up). Never blocks; a handler with no socket of
    its own (in a test) never counts as gone."""
    sock = getattr(handler, "connection", None)
    if sock is None:
        return False
    try:
        if not select.select([sock], [], [], 0)[0]:
            return False
        if isinstance(sock, ssl.SSLSocket):
            # coax's Plex server over TLS (an SSLSocket refuses MSG_PEEK). A player sends nothing more once it has
            # asked; what arrives is its close (a TLS alert, or the connection's end).
            return True
        return sock.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


def _unread(handler):
    """Bytes sent to this request's player that it has not taken yet (still in the socket). None when it cannot be
    told (not Linux, no socket): the caller then assumes nothing about the player."""
    sock = getattr(handler, "connection", None)
    if sock is None or not hasattr(termios, "TIOCOUTQ"):
        return None
    try:
        return struct.unpack("i", fcntl.ioctl(sock.fileno(), termios.TIOCOUTQ, b"\0\0\0\0"))[0]
    except (OSError, ValueError):
        return None


def _patient(handler):
    """From here on the player's request is never ended for being slow to take bytes: a paused player, or one whose
    buffer is full, stops reading for as long as it likes and reads on from the same answer afterwards. (The
    listener's 60 s socket timeout ended such an answer part way: the player was promised the rest of the file and
    got a connection that closed.) A player that is gone without a word (asleep, off the network) is found by TCP
    keep-alive instead, in about a minute."""
    sock = getattr(handler, "connection", None)
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        for name, value in (("TCP_KEEPIDLE", 30), ("TCP_KEEPINTVL", 10), ("TCP_KEEPCNT", 3)):
            if hasattr(socket, name):
                sock.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), value)
        sock.settimeout(SEND_WAIT)
    except (OSError, ValueError):
        pass


def _send(handler, play, want, data):
    """Hand bytes to the player, waiting as long as it takes them (see _patient); gives up at once when the read
    ended meanwhile (the play stopped, or its player asked for another read)."""
    sock = getattr(handler, "connection", None)
    if sock is None:
        return handler.wfile.write(data)
    view = memoryview(data)
    while view:
        try:
            sent = sock.send(view)
        except (socket.timeout, ssl.SSLWantWriteError, BlockingIOError):
            if play.stopped or want.done:
                raise
            continue
        view = view[sent:]


def _hard_close(resp):
    """Close a provider response at once, even while another thread is blocked reading it."""
    try:
        resp.raw.shutdown()   # urllib3 keeps the socket for this: with Connection: close the connection has none...
    except (AttributeError, RuntimeError, ValueError, OSError):
        pass
    try:   # ...and otherwise it is here (close would wait for the blocked read, up to the 30 s read timeout)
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


class Want:
    """One player request's bytes, start..end of the file. The play's fetcher fills it from the one provider
    connection; the request's own thread hands the bytes to the player. Guarded by its play's `cond`."""

    def __init__(self, start, end, small, open_ended=False):
        self.start = start
        self.open_ended = open_ended   # the player asked to the end of the file (bytes=N-): Infuse, Plex
        self.end = end                 # last byte (inclusive), known once the size is
        self.next = start              # next byte the fetcher must bring in
        self.buf = bytearray()         # brought in, not yet handed to the player
        self.small = small             # a small read (a seek's or a scrub picture's): fetched before playback
        self.done = False              # the request ended (sent whole, or its player went away)
        self.failed = None             # an HTTP status: the provider would not give these bytes
        self.made = time.monotonic()
        self.taken = self.made         # when its player last took bytes
        self.handler = None            # the request's handler: ending the want early shuts its socket
        self.whole = False             # handed to its player only once it is all in (an index or size read)
        self.unread = None             # bytes sent to its player and not taken yet, as last seen (_waited_on)...
        self.unread_at = self.made     # ...and when that last changed

    def give_up(self):
        """Under `cond`: the player gave this read up (it asked for another): it ends now, even with its thread
        blocked writing to a player that stopped reading it."""
        self.done = True
        sock = getattr(self.handler, "connection", None)
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def needs(self):
        """Bytes still to bring in."""
        return not self.done and self.failed is None and (self.end is None or self.next <= self.end)

    def room(self, ahead=AHEAD_MIN):
        """Room to bring more in: a large piece is held whole (its player takes it slowly, as it plays, while the
        connection moves on), anything reading to the end of the file up to its play's read-ahead."""
        return len(self.buf) < (ahead if self.open_ended else PIECE_HOLD)


class Play:
    """One viewer playing one title from one provider. The title never changes: its size and kept end of file
    belong to it."""

    def __init__(self, plays, client_ip, provider_id, item, name, stray=False):
        self.plays = plays
        self.client_ip = client_ip
        self.provider_id = provider_id
        self.item = item               # (kind, id, ext)
        self.name = name
        self.hold = None
        self.cond = threading.Condition()
        self.gen = 0                   # bumped when the play stops: a provider request being retried gives up
        self.upstream = None           # the one open provider response
        self.opening = False           # a provider connection is being opened
        self.wants = []                # the requests waiting for bytes (see Want)
        self.fetcher = None            # the thread holding the provider connection (see Plays._fetch)
        self.fed = 0.0                 # when the provider last sent bytes (monotonic)
        self.reading = None            # since when the fetcher has been waiting for the provider's next bytes
        self.at = None                 # file offset of the next byte the open connection gives...
        self.reach = JOIN              # ...and how far ahead of it a read may start and still be read on to
        self.cut = None                # the provider response closed to move a quiet connection (_leave_quiet)...
        self.move_to = None            # ...the read it moves to...
        self.may_move = True           # ...and whether it has brought bytes since, so it may be moved that way again
        self.big_since = None          # since when playback has had the connection's turn (see BIG_SLICE)...
        self.small_since = None        # ...or the small reads (see SMALL_SLICE)
        self.stopped = False
        self.released = False          # the line went back to the hub
        self.active = 0
        self.last_start = 0.0
        self.last_end = time.monotonic()
        self.size = None
        self.tail = None               # (offset, bytes) of the end of the file
        self.head = bytearray()        # the first HEAD bytes, as the connection passes them
        self.content_type = None
        self.source = None             # an M3U title's provider address
        self.steps = None              # (line id, [addresses]) the provider's redirects went through, after the
                                       # first: the last is the server that has the file (see Plays._reopen)
        self.converting = False        # coax's Plex server converts it for the viewer (read with VIEWER_HEADER)
        self.sent = 0
        self.earlier = 0               # bytes sent by this viewer's earlier plays of the title (see RESUME)
        self.pieces = False            # its player reads ahead in pieces with an end (an external player)
        self.left = False              # its viewer stopped it or started another title: no linger once nothing is open
        self.agent = ""                # the player's User-Agent: one player's titles, apart from another's at the address
        self.stray = stray             # made only by reads that look stray (see Plays.serve), not yet any other read
        self.resting = False           # its player opened another title: it holds no provider connection while idle
        self.ahead = AHEAD_MIN         # its read-ahead in bytes (Plays.ahead_for), worked out again every AHEAD_RECHECK
        self.hold_floor = 0            # eviction threshold floor while a paused buffer built under a larger
                                       # read-ahead drains (ahead_for sets it when the cap shrinks)
        self.ahead_at = None           # when it was last worked out (monotonic)
        self.ahead_logged = 0          # the read-ahead last written to the log
        self.unneeded = None           # since when no request has wanted bytes from the provider (monotonic)
        self.said_paused = False       # the Plex app that plays it says it is paused (see Plays.app_paused)
        self.started = time.time()

    def downloading(self, now):
        """Under `cond`: the provider is sending it bytes a request still waits for."""
        return now - self.fed < 1.0 and any(w.needs() for w in self.wants)

    def give_back(self):
        """Under `cond`: the hold to hand back to the hub, once, when the play is stopped and its provider connection
        is gone. Whichever thread sees that last releases it, so the line is never free while the panel still has a
        connection of this play."""
        if not self.stopped or self.upstream is not None or self.opening or self.hold is None or self.released:
            return None
        self.released = True
        return self.hold

    def rest(self):
        """Hold no provider connection while nothing is being read: closed now if idle, else once it goes idle. Waits
        for that, up to STOP_WAIT, so the caller's next title opens after this connection has gone. A longer download
        (another device at the address, most likely) goes on beside it, on a line of its own."""
        deadline = time.monotonic() + STOP_WAIT
        with self.cond:
            self.resting = True
            self.cond.notify_all()   # the fetcher closes it
            while self.upstream is not None and self.fetcher is not None and not self.stopped \
                    and time.monotonic() < deadline:
                self.cond.wait(0.02)

    def hold_limit(self):
        """The most this play keeps in memory for its players: its read-ahead plus two pieces, PLAY_HOLD at least,
        capped by this play's share of the aggregate budget across concurrent plays."""
        base = max(PLAY_HOLD, self.ahead + 2 * PIECE_HOLD, self.hold_floor)
        try:
            plays = sum(1 for p in list(self.plays._plays.values()) if not p.stopped)
        except Exception:  # noqa: BLE001 - a racing dict resize: the uncapped limit stands
            plays = 1
        if plays > 1:
            base = min(base, max(64 * 1024 * 1024, AGGREGATE_HOLD // plays))
        return base

    def keeps_line_for(self):
        """Seconds it keeps its line once nothing wants bytes from the provider (see LINGER). 0 for a title left."""
        if self.left:
            return 0.0
        if self.said_paused or self.converting or self.earlier + self.sent <= PROBE:
            return LINGER   # (coax's converter reads without gaps: when it stops reading, it has stopped)
        return LINGER_READING

    def park(self):
        """Nothing has wanted the provider for keeps_line_for(): give the line back, with a request possibly still open
        (a player that stopped reading a read to the end of the file, paused). Its socket stays open; the next bytes it
        wants take a line again. The caller, the fetcher, has closed the connection."""
        with self.cond:
            hold = None if self.stopped or self.upstream is not None or self.opening else self.hold
            self.hold = None if hold is not None else self.hold
        if hold is not None:
            self.plays.hub.vod_release(hold)
            log.debug("VOD: %s: nothing read for %.0f s, line given back", self.name, self.keeps_line_for())

    def stop(self):
        """End the play: close its provider connection, wait for it to be gone, then give the line back. A
        connection still opening after STOP_WAIT gives the line back itself once it has answered and been closed."""
        with self.cond:
            if self.stopped:
                return
            self.stopped = True
            self.gen += 1
            self.cond.notify_all()   # the fetcher ends, and fails the requests still waiting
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
        self._left = {}                # (client ip, provider id, kind, item id) -> until (monotonic): left by its viewer
        self._quiet = {}               # client ip -> until (monotonic): its viewer backed out (a Plex app's stop report)
        self._ended = {}               # (client ip, provider id, item) -> (started, bytes, ended (monotonic),
                                       # read ahead in pieces, left by its viewer, size, content type)
        self._janitor = None
        self._silences = {}            # provider id -> [(when (monotonic), seconds)] waits for its next bytes
        self._kept = {}                # (provider id, line id, item) -> (when, [addresses]): see _reopen
        # duration_of(provider id, "m"|"e", item id) -> the title's length in seconds or None. main points it at the
        # Plex server's probed facts; without it the bitrate is guessed (GUESS_RATE).
        self.duration_of = None

    # -- read-ahead -------------------------------------------------------------------------------------------------
    def note_silence(self, provider_id, seconds, now=None):
        """The provider made a read wait this long for its next bytes."""
        if seconds < SILENCE_MIN:
            return
        now = time.monotonic() if now is None else now
        with self._lock:
            kept = [(t, s) for t, s in self._silences.get(provider_id, ()) if now - t < SILENCE_WINDOW]
            kept.append((now, seconds))
            self._silences[provider_id] = kept[-200:]

    def longest_silence(self, provider_id, now=None):
        now = time.monotonic() if now is None else now
        with self._lock:
            return max((s for t, s in self._silences.get(provider_id, ()) if now - t < SILENCE_WINDOW), default=0.0)

    def rate_of(self, play):
        """The title's bitrate in bytes a second: its size over its length, else GUESS_RATE."""
        seconds = None
        if self.duration_of is not None and play.size:
            try:
                seconds = self.duration_of(play.provider_id, "e" if play.item[0] == "episode" else "m", play.item[1])
            except Exception:  # noqa: BLE001 - a guess is fine; playback never waits on this
                seconds = None
        if play.size and seconds and seconds > 60:
            return play.size / float(seconds)
        return GUESS_RATE

    def ahead_for(self, play, now=None):
        """The play's read-ahead in bytes (see AHEAD_MIN): enough video to outlast the provider's silences, with
        headroom. Worked out again every AHEAD_RECHECK seconds, so it follows the provider and the title."""
        now = time.monotonic() if now is None else now
        if play.ahead_at is not None and now - play.ahead_at < AHEAD_RECHECK:
            return play.ahead
        silence = self.longest_silence(play.provider_id, now)
        rate = self.rate_of(play)
        seconds = max(COVER_MIN, SILENCE_FACTOR * silence) * HEADROOM
        ahead = int(min(AHEAD_MAX, max(AHEAD_MIN, seconds * rate)))
        # Shared across concurrent plays (Dec 2026 review): AHEAD_MAX per play with no aggregate budget let two
        # plays on a bursty panel bank multiple GB between them. The cap is divided by the plays in flight
        # (never below AHEAD_MIN, the freeze protection); one play's budget is unchanged. ahead_for runs under
        # play.cond, so the count is a snapshot: stopped plays excluded, no lock taken (RevEngine review).
        try:
            plays = sum(1 for p in list(self._plays.values()) if not p.stopped)
        except Exception:  # noqa: BLE001 - a racing dict resize: the plain length is close enough
            plays = len(self._plays)
        if plays > 1:
            ahead = min(ahead, max(16 * 1024 * 1024, AHEAD_MAX // plays))
        # A smaller fetch window must not evict a buffered paused response built under the larger one
        # (CodeRabbit review, PR #43): keep the previous eviction threshold as a floor until the buffer drains.
        new_limit = max(PLAY_HOLD, ahead + 2 * PIECE_HOLD)
        held_now = sum(len(w.buf) for w in play.wants)
        if held_now > new_limit:
            play.hold_floor = max(play.hold_floor, play.hold_limit())
        elif held_now <= new_limit:
            play.hold_floor = 0
        play.ahead = ahead
        play.ahead_at = now
        if play.ahead != play.ahead_logged:
            play.ahead_logged = play.ahead
            log.info("VOD: %s: reading up to %d MB ahead (%.0f s of video at %.1f Mbit/s; longest provider silence "
                     "lately %.0f s)", play.name, play.ahead // 2**20, play.ahead / rate, rate * 8 / 1e6, silence)
        return play.ahead

    # -- bookkeeping ------------------------------------------------------------------------------------------------
    def status(self):
        """The plays holding a line now, for the Status page: each one uses a provider connection like a tune."""
        with self._lock:
            # Not coax's own read of a title's facts (OWN_READS): no viewer is watching it, and "127.0.0.1" with an id
            # for a name is only confusing for the second or two it lasts. Its line still counts on the Status page.
            plays = [p for p in self._plays.values() if not p.stopped and p.hold is not None
                     and p.client_ip != OWN_READS]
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

    def stop_idle(self, client_ip, provider_id=None, wait=2.0, files=None):
        """Stop a viewer's plays once they have nothing open, at once instead of after LINGER, waiting up to `wait`
        seconds for a request still winding down. For coax's own reads (the Plex facade's ffprobe), whose line the
        viewer's play that follows needs on a one-line provider. `files`, as in stop_viewer, limits it to those: a
        report that a viewer stopped one title must not end the next title, idle for a moment between two reads."""
        only = None if files is None else {(pid, "episode" if kind in ("e", "episode") else "movie", str(item_id))
                                           for pid, kind, item_id in files}
        deadline = time.monotonic() + wait
        stopped = 0
        while True:
            with self._lock:
                mine = [p for (ip, pid, item), p in self._plays.items()
                        if ip == client_ip and (provider_id is None or pid == provider_id) and not p.stopped
                        and (only is None or (pid, item[0], item[1]) in only)]
            for play in mine:
                if play.active == 0:
                    play.stop()
                    stopped += 1
            if all(p.stopped for p in mine) or time.monotonic() > deadline:
                return stopped
            time.sleep(0.05)

    def stop_viewer(self, client_ip, files=None):
        """End every play of this viewer now, even one with a connection open. The player asks again from where it
        is if it plays on. (Not for a pause: a paused play gives its line back by itself, see app_paused.)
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

    def app_paused(self, client_ip, files, paused=True):
        """A Plex app reports this title paused (or, with paused=False, playing on): its line goes back soon after the
        reads stop, LINGER rather than LINGER_READING. Any app that reports gets this; none has to."""
        only = {(pid, "episode" if kind in ("e", "episode") else "movie", str(item_id)) for pid, kind, item_id in files or []}
        with self._lock:
            mine = [p for (ip, pid, item), p in self._plays.items()
                    if ip == client_ip and (pid, item[0], item[1]) in only and not p.stopped]
        for play in mine:
            with play.cond:
                play.said_paused = paused
                play.cond.notify_all()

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

    def stopped_title(self, client_ip, files):
        """A Plex app says its viewer stopped this title ([(provider id, "m"|"e", item id)], every version): its play
        ends now, even with a read open, for every player, and stray reads of it (Native Player's background reads go
        on after the viewer backed out) are refused for LEFT_FOR. Opening it again from its first byte lets it through
        again, and so does a read to the end of the file."""
        until = time.monotonic() + LEFT_FOR
        names = {(pid, "episode" if kind in ("e", "episode") else "movie", str(item_id)) for pid, kind, item_id in files}
        with self._lock:
            mine = [p for (ip, pid, it), p in self._plays.items()
                    if ip == client_ip and (pid, it[0], it[1]) in names and not p.stopped]
            ended = {(pid, it[0], it[1]) for (ip, pid, it), v in self._ended.items() if ip == client_ip}
            for key, value in list(self._ended.items()):   # no refill of a title its viewer has left (see _refill)
                if key[0] == client_ip and (key[1], key[2][0], key[2][1]) in names:
                    self._ended[key] = value[:4] + (True,) + value[5:]
            for name in names:
                if name in ended or any((p.provider_id, p.item[0], p.item[1]) == name for p in mine):
                    self._left[(client_ip,) + name] = until
            strays = [p for (ip, _pid, _it), p in self._plays.items()
                      if ip == client_ip and not p.stopped and p.stray and p not in mine]
            # Backed out: until the viewer opens something again, this player's reads of titles it has no play of
            # are its background reads of earlier titles (Native Player goes on with them), and take no line. Not
            # when something else plays at this address: the report may be for the title before it.
            if not any(ip == client_ip and not p.stopped and not p.stray and (pid, it[0], it[1]) not in names
                       for (ip, pid, it), p in self._plays.items()):
                self._quiet[client_ip] = until
        for play in mine + strays:   # even with a read open: Native Player can leave a piece open, unread
            with play.cond:
                play.left = True
            # stop() may wait for a connection still opening: not in the Plex app's request
            threading.Thread(target=play.stop, name="vod-stop", daemon=True).start()

    def opened_title(self, client_ip, files):
        """A Plex app says its viewer is starting this title ([(provider id, "m"|"e", item id)], every version): the
        viewer is back on it, whatever a stop report said a moment ago. Its reads are no longer the stray reads of a
        title left (refused for LEFT_FOR, or held back STRAY_WAIT): a player going back into a title part way reads
        pieces away from its start, and those were turned away or made to wait until the two minutes were up."""
        names = {(pid, "episode" if kind in ("e", "episode") else "movie", str(item_id)) for pid, kind, item_id in files or []}
        if not names:
            return
        with self._lock:
            self._quiet.pop(client_ip, None)
            for name in names:
                self._left.pop((client_ip,) + name, None)
            for key, value in list(self._ended.items()):
                if key[0] == client_ip and (key[1], key[2][0], key[2][1]) in names and value[4]:
                    self._ended[key] = value[:4] + (False,) + value[5:]

    def _backed_out(self, client_ip, provider_id, item):
        """A read, not an open, of a title with no play, from an address whose viewer backed out a moment ago."""
        with self._lock:
            until = self._quiet.get(client_ip)
            if until is None or time.monotonic() >= until:
                self._quiet.pop(client_ip, None)
                return False
            return self._plays.get((client_ip, provider_id, item)) is None

    def _elsewhere(self, client_ip, provider_id, item, agent):
        """This title has no play from this address, and the same player (address and User-Agent) is playing
        another title for real: a read of this one now is a stray background read of a title it left."""
        with self._lock:
            if self._plays.get((client_ip, provider_id, item)) is not None:
                return False
            return any(ip == client_ip and it != item and (p.pieces or not p.stray) and p.agent == agent
                       and not p.stopped for (ip, _pid, it), p in self._plays.items())

    def _refill(self, client_ip, provider_id, item):
        """This player really played the title in pieces and nothing says its viewer left: its next read is the same
        play going on after minutes from its buffer, so it waits for nothing (a seek must not be held up), and a large
        piece is a refill even while another device at this address plays."""
        with self._lock:
            ended = self._ended.get((client_ip, provider_id, item))
            return ended is not None and ended[3] and not ended[4] and time.monotonic() - ended[2] <= REFILL_FOR

    def _stray_waits(self, client_ip, provider_id, item, agent):
        """A read that looks stray, of a title with no play and with nothing else going on. When Native Player comes
        back to the screen to play another title it first goes on with its reads of the old one, about a second before
        it opens the new one, and those would take a line and a provider connection for the old title just then. So such a read takes nothing yet: it waits briefly. True: the player opened another title (or its
        viewer backed out), refuse it. False: a play of this title began (it joins that), or nothing happened, and it
        goes on as a real read: a player reading on after a long pause is only held up this once."""
        deadline = time.monotonic() + STRAY_WAIT
        while True:
            with self._lock:
                if self._plays.get((client_ip, provider_id, item)) is not None:
                    return False
            if self._elsewhere(client_ip, provider_id, item, agent) or self._backed_out(client_ip, provider_id, item):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def _refuse(self, handler, status, why, item):
        log.debug("VOD: refused %s %s (%s), %d: %s", item[0], item[1], handler.headers.get("Range"), status, why)
        return handler.send_error(status, why)

    def _was_left(self, client_ip, provider_id, item, wanted):
        """A read of a title its viewer left for another a moment ago, other than opening it again from its start, or
        reading on to the end of the file (Native Player reads in pieces with an end; another viewer behind the same
        address, resuming, may not)."""
        key = (client_ip, provider_id, item[0], item[1])
        if wanted is not None and wanted[0] is not None and wanted[1] is None:
            return False
        with self._lock:
            until = self._left.get(key)
            if until is None:
                return False
            if time.monotonic() >= until or wanted is None or wanted[0] == 0:
                del self._left[key]   # opened again (or long ago): the viewer is back on it
                return False
        return True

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
            for old in [k for k, v in self._ended.items() if now - v[2] > REFILL_FOR]:
                del self._ended[old]
            self._ended[key] = (play.started, play.earlier + play.sent, now, play.pieces, play.left, play.size,
                                play.content_type)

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
                every = list(self._plays.values())
                idle = [p for p in every if p.active == 0 and now - p.last_end > p.keeps_line_for()]
            for play in idle:
                try:
                    play.stop()
                except Exception:  # noqa: BLE001 - this thread ends every linger: it must go on
                    log.exception("VOD: stopping %s", play.name)

    def _play_for(self, client_ip, provider, item, title=None, fresh=False, agent="", stray=False, reads_on=False):
        kind, item_id, _ext = item
        key = (client_ip, provider["id"], item)
        if fresh and client_ip != OWN_READS:   # first, whichever way this goes: the player is on this title now
            self._leave_others(client_ip, item, agent)
        with self._lock:
            if self._janitor is None:
                self._janitor = threading.Thread(target=self._sweep, name="vod-janitor", daemon=True)
                self._janitor.start()
            play = self._plays.get(key)
            if play is not None and not play.stopped and not (fresh and (play.left or play.hold is None)):
                return play   # (a play that gave its line back, opened again, goes through a new one's takeover)
            reopened = play if play is not None and not play.stopped else None
            left_until = self._left.get((client_ip, provider["id"], kind, item_id))
        if reopened is not None:   # the viewer left this title and opens it again: a new play, from nothing
            reopened.stop()
        if left_until is not None and not fresh and not reads_on and time.monotonic() < left_until:
            return None   # a stray read of a title its viewer left that raced past serve's check (_was_left)
        name = title or self.title(kind, item_id, provider["id"]) or ("%s %s" % (kind, item_id))
        play = Play(self, client_ip, provider["id"], item, name, stray=stray)
        play.agent = agent
        taken = []                     # this player's plays of other titles the takeover below ended
        with self._lock:
            ended = self._ended.get(key)
        if ended is not None and time.monotonic() - ended[2] <= (REFILL_FOR if ended[3] else RESUME) and not fresh:
            # The same play going on (a long pause ended it): its time and bytes carry on, and its size is known, so no
            # extra connection at byte 0 to learn it. Opening the title again (from its first byte) is a new play and
            # starts from nothing.
            play.started, play.earlier, play.pieces = ended[0], ended[1], ended[3]
            play.size, play.content_type = ended[5], ended[6]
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
                            if (ip == client_ip or (client_ip != OWN_READS and (ip == OWN_READS or p.earlier + p.sent <= PROBE)))
                            and pid == provider["id"] and not p.stopped]
                # A viewer's own plays give way only once idle: nothing open and no request for BURST. A new play
                # whose first request has not started yet, or a player between two reads, is not idle; neither is
                # someone else at the same address in the middle of another title. coax's probe gives way at once;
                # another address's probe (a media server's ffprobe) once it has been idle PROBE_IDLE.
                now = time.monotonic()
                # An external player reading in pieces (Native Player) plays one title at a time: when it opens another
                # (from its first byte), its other title gives way at once, even with a piece it gave up on still
                # open, but never one it is still reading playback from.
                # A read that is not an open (a background read of another title) never takes the line from such a
                # player's play.
                idle = [p for p in mine
                        if (p.active == 0 and now - p.last_end >= (BURST if p.client_ip == client_ip else PROBE_IDLE)
                            and not (p.pieces and p.client_ip == client_ip and not fresh))
                        or (p.client_ip == OWN_READS and client_ip != OWN_READS)
                        or (fresh and p.client_ip == client_ip and p.item != item and p.agent == agent
                            and (p.stray or (p.pieces and not p.downloading(now))))]
                for old in idle:
                    log.info("VOD: %s moved on from %s to %s", client_ip, old.name, name)
                    if (old.pieces or old.stray) and old.client_ip == client_ip and old.item != item \
                            and old.agent == agent:
                        taken.append(old)
                        with old.cond:
                            old.left = True   # before stop() remembers it: no refill of a title taken over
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
            now = time.monotonic()
            gone = (client_ip, provider["id"], kind, item_id)
            if not fresh and ((self._left.get(gone, 0) > now and not reads_on) or self._refused.get(gone, 0) > now):
                self.hub.vod_release(hold)   # left or stopped by hand while this read waited for a line
                return None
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
        if taken:
            # This player has left those titles: their stray background reads are refused rather than taking a line
            # back.
            self._mark_left(client_ip, taken)
        return play

    def _mark_left(self, client_ip, plays):
        with self._lock:
            for old in plays:
                self._left[(client_ip, old.provider_id, old.item[0], old.item[1])] = time.monotonic() + LEFT_FOR
        for old in plays:
            with old.cond:
                old.left = True

    def _leave_others(self, client_ip, item, agent):
        """A player opened `item`, before it takes a line or a provider connection. Its stray plays of other titles
        (made only by its background reads, as Native Player resumes them for the title it played before) end first,
        connection closed: a new title never opens beside them, and they would keep the player waiting. A title it
        really played stays (the app's stopped report or its linger ends it, so viewers sharing an address keep their
        plays) but holds no provider connection while nothing is being read from it."""
        with self._lock:
            mine = [p for (ip, _pid, it), p in self._plays.items()
                    if ip == client_ip and it != item and not p.stopped and p.agent == agent]
        strays = [p for p in mine if p.stray]
        if strays:
            self._mark_left(client_ip, strays)
        for old in strays:
            old.stop()
        for old in mine:
            if not old.stray:
                old.rest()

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
        from app.providers import net as netmod

        # Through the provider's own endpoint, like every other provider request: a title read direct while the
        # guide and the streams go through an exit would show that panel two addresses for one account, which is
        # what gets a line flagged. `proxies_for` returns nothing when egress is off or unanswered, so this is
        # direct exactly as before in that case.
        proxies = netmod.proxies_for(play.provider_id) or None
        deadline = time.monotonic() + RETRY_FOR
        delay = 0.5
        while True:
            status = None
            headers = {"User-Agent": USER_AGENT}
            if range_header:
                headers["Range"] = range_header
            try:
                resp = self.http.get(url, headers=headers, stream=True, timeout=TIMEOUT, proxies=proxies)
            except (requests.RequestException, ValueError):   # (a provider's malformed redirect is a ValueError)
                status = 502
            else:
                if resp.status_code < 400 or resp.status_code == 416:
                    return resp
                status = resp.status_code
                _hard_close(resp)
                log.info("VOD: %s: provider answered %s", play.name, status)
                if status not in BUSY:
                    raise UpstreamError(status)
            if time.monotonic() + delay > deadline or play.gen != my or play.stopped:
                raise UpstreamError(status)
            time.sleep(delay)
            delay = min(delay * 2, 2.0)

    def _reopen(self, play, range_header):
        """The play's connection opened again (a seek, a small read, playing on after a pause) without asking the
        provider from the start: a player moves the connection all the time, and every move cost every step of the
        provider's redirects again (the first one alone can take seconds). The play keeps the addresses its first
        open went through (Play.steps). The last one, the server that has the file, is asked first; when it will not
        give the file any more (its link ran out, or another open of this account replaced it), the step before it,
        which hands out a new link, and so on back. None when no step answers with the file or the play is on another
        line now: the caller then asks the provider from the start, exactly as for the first open. The addresses are
        never logged (they can carry the login or a token). They are kept for the title too (Plays._kept), for
        KEEP_STEPS: the play that follows coax's own read of a title's format, or the same title played on later,
        does not pay for the whole walk again either. A kept address is believed only when it answers with the very
        bytes asked for, of a file of the size known (an old link can answer with a page, or with another range):
        anything else is a step that no longer works."""
        hold = play.hold
        if hold is None:
            return None
        where = (play.provider_id, hold.line_id, play.item)
        steps, size = play.steps, play.size
        with self._lock:
            kept = self._kept.get(where)
        if kept is not None and time.monotonic() - kept[0] < KEEP_STEPS:
            size = size or kept[2]
            if steps is None:
                steps = (hold.line_id, list(kept[1]))
        asked = _RANGE.match(range_header)
        if not steps or steps[0] != hold.line_id:
            play.steps = None
            return None
        from app.providers import net as netmod
        addresses = list(steps[1])
        while addresses and not play.stopped:
            resp = None
            try:
                resp = self.http.get(addresses[-1], headers={"User-Agent": USER_AGENT, "Range": range_header},
                                     stream=True, timeout=TIMEOUT,
                                     proxies=netmod.proxies_for(play.provider_id) or None)
            except (requests.RequestException, ValueError):
                pass
            answer = _CONTENT_RANGE.search(resp.headers.get("Content-Range") or "") if resp is not None else None
            if resp is not None and resp.status_code == 206 and answer and asked \
                    and answer.group(1) == asked.group(1) and (not size or int(answer.group(3)) == size):
                onward = [r.url for r in getattr(resp, "history", None) or ()][1:]   # (the first is the one asked)
                if onward or getattr(resp, "history", None):
                    addresses += onward + [resp.url]
                addresses = addresses[-KEPT_STEPS:]
                play.steps = (hold.line_id, addresses)
                self._keep(where, addresses, int(answer.group(3)))
                return resp
            if resp is not None:
                _hard_close(resp)
                log.debug("VOD: %s: a kept address answered %s; asking the step before it", play.name,
                          resp.status_code)
            addresses.pop()
        play.steps = None
        self._keep(where, None)
        log.info("VOD: %s: the provider's kept addresses no longer answer; asking it from the start", play.name)
        return None

    def _keep(self, where, addresses, size=None):
        """Remember (or, with None, forget) the addresses a title's open went through, and the file's size (see
        _reopen)."""
        now = time.monotonic()
        with self._lock:
            if addresses:
                self._kept[where] = (now, list(addresses), size or (self._kept.get(where) or (0, 0, None))[2])
            else:
                self._kept.pop(where, None)
            if len(self._kept) > 256:
                for old in [k for k, v in self._kept.items() if now - v[0] >= KEEP_STEPS] or [next(iter(self._kept))]:
                    self._kept.pop(old, None)

    def _note(self, play, resp):
        """Learn the file's size and type from a provider answer."""
        match = _CONTENT_RANGE.search(resp.headers.get("Content-Range") or "")
        if match:
            play.size = int(match.group(3))
        elif resp.status_code == 200 and resp.headers.get("Content-Length", "").isdigit():
            play.size = int(resp.headers["Content-Length"])
        play.content_type = play.content_type or resp.headers.get("Content-Type")
        return match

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
            return self._refuse(handler, 410, "stopped from coax's Status page", item)
        if self._was_left(viewer, provider_id, item, parse_range(handler.headers.get("Range"))):
            # Native Player goes on reading a title in the background (its scrub pictures) after its viewer moved
            # on; a Plex server reads its own disk for that, coax would take a provider line. Opening the title
            # again starts at its first byte, which is always let through.
            return self._refuse(handler, STRAY_STATUS, "the viewer left this title", item)
        opening = parse_range(handler.headers.get("Range"))
        fresh = opening is None or opening[0] == 0
        # What a stray read looks like: a read with an end, away from the start. Native Player reads its title in pieces
        # with an end, and every time it really opens one it reads the first byte first; the player it played the title
        # before in goes on where it stopped when it comes back to the screen, scrub pictures and playback pieces alike
        # (a 4 MB piece of the title before took a second line at 22:25:59). A read on to the end of the file (Infuse,
        # the Plex apps resuming partway) is never taken for one.
        stray = not fresh and opening[0] is not None and opening[1] is not None \
            and not (opening[1] - opening[0] + 1 > PROBE_PIECE and self._refill(viewer, provider_id, item))
        agent = handler.headers.get("User-Agent") or ""
        if fresh:
            with self._lock:
                self._quiet.pop(viewer, None)   # the viewer opens something: the player is in use again
        elif stray and self._backed_out(viewer, provider_id, item):
            return self._refuse(handler, STRAY_STATUS, "the viewer backed out", item)
        if stray and self._elsewhere(viewer, provider_id, item, agent):
            # Native Player picks its old title's background reads up again later, even minutes after the viewer
            # moved on; while that player plays another title, those reads take no line.
            return self._refuse(handler, STRAY_STATUS, "the player is on another title", item)
        if stray and viewer != OWN_READS and not self._refill(viewer, provider_id, item) \
                and self._stray_waits(viewer, provider_id, item, agent):
            return self._refuse(handler, STRAY_STATUS, "the player opened another title", item)
        play = self._play_for(viewer, provider, item, title, fresh=fresh, agent=agent, stray=stray,
                              reads_on=opening is not None and opening[0] is not None and opening[1] is None)
        if play is None:
            if stray and self._left.get((viewer, provider_id, item[0], item[1]), 0) > time.monotonic():
                return self._refuse(handler, STRAY_STATUS, "the viewer left this title", item)
            return self._refuse(handler, 503, "no free provider line", item)
        if not stray:
            play.stray = False
        if fresh:
            play.resting = False   # the player is back on it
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

    def _answer_ended(self, handler, play, want):
        """Answer a request that ended before its first byte: its title was left, the provider failed it, or its play
        stopped (a tune took the line: the player may ask again)."""
        if play.left:
            return self._refuse(handler, STRAY_STATUS, "the viewer left this title", play.item)
        return self._refuse(handler, want.failed or 503, "provider error" if want.failed else "play stopped", play.item)

    def _serve(self, handler, provider, play, item, head, wanted):
        handler.close_connection = True
        span = self._from_tail(play, wanted)
        if span is not None:   # an index read: from memory, the provider connection carries on
            start, end = span
            self._send_head(handler, 206, play, end - start + 1, "bytes %d-%d/%d" % (start, end, play.size))
            if not head:
                with play.cond:
                    offset, body = play.tail
                    body = bytes(body[start - offset:end - offset + 1])
                handler.wfile.write(body)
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

        # The size first (from the provider's first answer): ranges counted from the end and every header need it.
        if play.size is None:
            probe = self._want(play, provider, 0, 0, small=True, handler=handler, whole=True)
            ok = self._await(play, probe, lambda: play.size is not None)
            self._drop(play, probe)
            if not ok:
                return self._answer_ended(handler, play, probe)
        size = play.size
        if head:
            return self._send_head(handler, 200, play, size)
        if wanted is None:
            start, last = 0, size - 1
        elif wanted[0] is None:
            start, last = max(size - wanted[1], 0), size - 1
        else:
            start, last = wanted[0], size - 1 if wanted[1] is None else min(wanted[1], size - 1)
        if start >= size:
            handler.send_response(416)
            handler.send_header("Content-Range", "bytes */%d" % size)
            handler.send_header("Content-Length", "0")
            handler.end_headers()
            return
        closed = wanted is not None and wanted[0] is not None and wanted[1] is not None
        if closed and play.client_ip != OWN_READS and last - start + 1 > PROBE_PIECE:
            play.pieces = True   # an external player reading ahead in pieces (Native Player)
        if not closed and start >= size - TAIL and play.tail is None:
            # An index read near the end, to the end of the file (Infuse, the Plex apps): the whole end of the file is
            # fetched once and kept, so the player's later index reads (one per seek) never move the connection. A read
            # with an end (Native Player's, once per open) takes just what it asks: at 22:40:55 a player waiting on 28 KB
            # waited on all 4 MB, for 17 s, while the provider sent nothing.
            tail = self._want(play, provider, size - TAIL if size > TAIL else 0, size - 1, small=True, handler=handler,
                              whole=True)
            ok = self._await(play, tail, lambda: tail.next > tail.end)
            with play.cond:
                if ok and play.tail is None:
                    play.tail = (tail.start, bytes(tail.buf))
            self._drop(play, tail)
            if not ok:
                return self._answer_ended(handler, play, tail)
            return self._serve(handler, provider, play, item, head, wanted)   # now from memory
        small = closed and start > 0 and last - start + 1 < SMALL_PIECE
        want = self._want(play, provider, start, last, small=small, open_ended=not closed, handler=handler)
        try:
            # Headers once the first bytes are in: a provider that refuses the range is answered as it answered.
            if not self._await(play, want, lambda: want.buf or want.next > want.end):
                return self._answer_ended(handler, play, want)
            if wanted is None:
                self._send_head(handler, 200, play, size)
            else:
                self._send_head(handler, 206, play, last - start + 1, "bytes %d-%d/%d" % (start, last, size))
            sent = start
            _patient(handler)
            while sent <= last:
                with play.cond:
                    deadline = time.monotonic() + RETRY_FOR + CLOSE_WAIT
                    while not want.buf and not play.stopped and not want.done and want.failed is None:
                        if _player_gone(handler) or time.monotonic() > deadline:
                            want.done = True   # its player left, or no bytes for this long: it asks again
                            break
                        self._leave_quiet(play)
                        play.cond.wait(0.25)
                    if not want.buf:
                        break   # stopped, failed, or ended for a newer read
                    data = bytes(want.buf[:CHUNK])
                    del want.buf[:len(data)]
                    want.taken = time.monotonic()
                    play.cond.notify_all()   # room for the fetcher
                _send(handler, play, want, data)
                play.sent += len(data)
                sent += len(data)
        except Exception:  # noqa: BLE001 - the player went away
            pass
        finally:
            self._drop(play, want)

    # -- the fetcher: the play's one provider connection ----------------------------------------------------------
    def _want(self, play, provider, start, end, small=False, open_ended=False, handler=None, whole=False):
        """Register a request's bytes with the play and wake its fetcher (started on first use)."""
        want = Want(start, end, small, open_ended)
        want.handler = handler
        want.whole = whole
        with play.cond:
            if len(play.wants) >= MAX_WANTS:
                want.done = True   # at the cap: this read ends at once (its player asks again later)
                return want
            have = len(play.head)
            if start < have:   # the beginning is in memory: only the rest needs the connection (which is just past it)
                last = have - 1 if end is None else min(end, have - 1)
                want.buf += play.head[start:last + 1]
                want.next = last + 1
            # A read to the end of the file (Infuse, Plex) is given up by its player when it asks for another one (a
            # seek): the old one ends now. A read with an end beside it (an index, a scrub picture, a probe) ends
            # nothing: the player is still playing from the read it has, and closing that under it made it ask for
            # the same bytes again, a new provider connection every time.
            for other in play.wants:
                if other.open_ended and open_ended:
                    other.give_up()
            play.wants.append(want)
            if play.fetcher is None and not play.stopped:
                play.fetcher = threading.Thread(target=self._fetch, args=(play, provider), name="vod-fetch",
                                                daemon=True)
                play.fetcher.start()
            play.cond.notify_all()
        return want

    def _drop(self, play, want):
        with play.cond:
            want.done = True
            if want in play.wants:
                play.wants.remove(want)
            play.cond.notify_all()

    def _waited_on(self, want, now, low):
        """Under `cond`: a player is waiting on this request's next bytes from the provider. Not when it holds bytes
        it is not taking: banked here and untouched for TAKING, or sent and lying in its socket with none of them
        taken for TAKING (a piece left open, a player whose own buffer is full). A player still drawing its socket
        down, however slowly, is reading: it is waiting. Unknown counts as waiting."""
        if want.whole:
            return True   # an index or size read, handed over only once it is all in
        if want.buf:
            return len(want.buf) < low and now - want.taken < TAKING
        unread = _unread(want.handler)
        if not unread:
            want.unread = None   # all taken: what lies there next is new
            return True
        if unread != want.unread:
            want.unread, want.unread_at = unread, now
        return now - want.unread_at < TAKING

    def _leave_quiet(self, play):
        """Under `cond`, from a request waiting with no bytes: the connection is where no player needs it and has
        sent nothing for QUIET_MOVE, so it moves now, to a read a player is waiting on. The fetcher chooses where the
        connection goes only when bytes arrive; a seek made during one of the provider's silences waited the silence
        out (5 to 30 s) on a connection its player had already left. Never when a player is waiting on the
        connection's next bytes: a quiet connection someone reads from is left alone, however long (see TIMEOUT).
        And once moved from reads that still want bytes, it is not moved this way again until it has brought some:
        a provider silent everywhere is not reconnected to over and over."""
        resp, since, at = play.upstream, play.reading, play.at
        now = time.monotonic()
        if resp is None or since is None or at is None or now - since < QUIET_MOVE:
            return
        low = max(LOW_MIN, LOW_SECONDS * self.rate_of(play))
        waiting = [w for w in play.wants if w.needs() and w.room(play.ahead)]
        here = [w for w in waiting if at <= w.next <= at + play.reach]
        if any(self._waited_on(w, now, low) for w in here) or (here and not play.may_move):
            return
        there = [w for w in waiting if w not in here and not w.buf and self._waited_on(w, now, low)]
        if not there:
            return
        small = [w for w in there if w.small]
        play.move_to = min(small, key=lambda w: w.made) if small else max(there, key=lambda w: w.made)
        play.may_move = False
        play.cut = resp        # no failure of any read (see _fetch)
        play.reading = None    # once
        _hard_close(resp)

    def _await(self, play, want, ready):
        """Wait, under the play's lock, until `ready()`; False when the play stopped, the player gave the read up
        for another, or the provider failed it."""
        deadline = time.monotonic() + RETRY_FOR + CLOSE_WAIT
        with play.cond:
            while not ready() and not play.stopped and not want.done and want.failed is None \
                    and time.monotonic() < deadline:
                if _player_gone(want.handler):   # it gave the read up: the connection must not move for it
                    want.done = True
                    break
                self._leave_quiet(play)
                play.cond.wait(0.25)
            return ready() and not play.stopped and not want.done

    def _pick(self, play, pos):
        """Under `cond`: the request the connection serves next. Native Player keeps two small reads waiting nearly all
        the time (it reads scrub pictures all over the file, the next as soon as the last is done), so small reads and
        playback take turns when both wait, or one starves: small reads first (the player may be waiting on a seek's),
        one at least, then playback until it has what it asked for or BIG_SLICE is up. When only one of them waits it
        has the connection. Among playback pieces, the one that carries on from where the connection is, else the
        oldest."""
        ahead = self.ahead_for(play)
        waiting = [w for w in play.wants if w.needs() and w.room(ahead)]
        held = sum(len(w.buf) for w in play.wants)
        if held >= play.hold_limit():
            # Native Player can leave pieces open and unread. Their memory goes before any more is brought in.
            now = time.monotonic()
            stale = [w for w in play.wants if w.buf and now - w.taken >= STALE_READ]
            if stale:
                stalest = min(stale, key=lambda w: w.taken)
                stalest.give_up()
                stalest.buf.clear()
            waiting = []
        if not waiting:
            play.big_since = play.small_since = None
            return None
        small = [w for w in waiting if w.small]
        big = [w for w in waiting if not w.small]
        now = time.monotonic()
        under_way = [w for w in small if w.next == pos and w.next > w.start]
        if small and big:
            if play.big_since is not None:
                if now - play.big_since >= BIG_SLICE:
                    play.big_since, play.small_since = None, now
            else:
                if play.small_since is None:
                    play.small_since = now
                skipped_since = max(play.small_since, min(w.made for w in big))
                if now - skipped_since >= SMALL_SLICE and not under_way:
                    play.big_since, play.small_since = now, None
        elif big:
            play.small_since = None
            if play.big_since is None:
                play.big_since = now
        else:
            play.big_since = None
            if play.small_since is None:
                play.small_since = now
        if play.big_since is None:
            return under_way[0] if under_way else min(small, key=lambda w: w.made)
        # A read running dry comes first, and of those a fast-forward's (the newest): with a deep read-ahead an older
        # read is still filling its bank, and serving it first left a seek waiting until that bank was full.
        low = max(LOW_MIN, LOW_SECONDS * self.rate_of(play))
        dry = [w for w in big if len(w.buf) < low]
        pool = dry or big
        if pos is not None:
            ahead = [w for w in pool if pos <= w.next <= pos + JOIN]   # read on rather than move
            if ahead:
                return min(ahead, key=lambda w: w.next)
        if dry:
            # The newest: a fast-forward's. But a player that reads in pieces asks for two that follow one another at
            # once, and the picture needs the first of them: of pieces that follow one another, the earliest in the
            # file (bringing the second in whole first kept a seek waiting for its picture 4 s longer).
            first = max(dry, key=lambda w: w.made)
            while True:
                before = [w for w in dry if w is not first and w.end is not None and w.end + 1 == first.start]
                if not before:
                    return first
                first = before[0]
        return min(big, key=lambda w: len(w.buf))   # every read has some banked: the one with least

    def _fetch(self, play, provider):
        """The play's fetcher: one provider connection at a time, moved to whichever request comes next. Bytes go
        to every request waiting at the connection's position, so neighbouring pieces share one read."""
        resp = chunks = None
        brought = False                # the open connection has brought a request some bytes
        pos = None                     # file offset of the next byte the open connection gives
        reach = JOIN                   # how far ahead of pos a read may start and still be read on to
        tries = 0
        try:
            while True:
                with play.cond:
                    target = None
                    park = False
                    while not play.stopped:
                        target = self._pick(play, pos)
                        to, play.move_to = play.move_to, None
                        if to is not None and to in play.wants and to.needs() and to.room(play.ahead):
                            target = to   # the read a quiet connection was moved for (see _leave_quiet)
                        if target is not None:
                            play.unneeded = None
                            break
                        now = time.monotonic()
                        if play.unneeded is None:
                            play.unneeded = now
                        park = now - play.unneeded >= play.keeps_line_for() and (resp is not None or play.hold is not None)
                        if park or (play.resting and resp is not None):
                            break
                        play.cond.wait(0.5)
                    if play.stopped:
                        return
                if target is None:   # nothing is read: no connection held, and after LINGER no line
                    if resp is not None:
                        self._close_upstream(play, resp)
                    resp = chunks = pos = None
                    if park:
                        play.park()
                    continue
                if play.hold is None and not self._take_line(play, provider, target):
                    continue
                with play.cond:
                    need = target.next
                if resp is None or pos is None or not (pos <= need <= pos + reach):
                    # Move the connection: the old one closes first (one connection per play, always).
                    if resp is not None:
                        self._close_upstream(play, resp)
                        resp = chunks = None
                    with play.cond:
                        if play.stopped:
                            return
                        play.opening = True
                    try:
                        resp = self._reopen(play, "bytes=%d-" % need)
                        chained = resp is None   # asked of the provider from the start, redirects and all
                        if chained:
                            url = self._url(provider, play)
                            resp = self._open(play, play.gen, url, "bytes=%d-" % need)
                    except UpstreamError as exc:
                        resp = None
                        with play.cond:
                            play.opening = False
                            tries += 1
                            if tries >= OPEN_TRIES:   # this request cannot be had: it fails, the others go on
                                target.failed = exc.status if exc.status < 500 else 502
                                tries = 0
                            play.cond.notify_all()
                            hold = play.give_back()
                        if hold is not None:
                            self.hub.vod_release(hold)
                        continue
                    with play.cond:
                        play.opening = False
                        if play.stopped or resp.status_code not in (200, 206):
                            if resp.status_code not in (200, 206):
                                target.failed = 416 if resp.status_code == 416 else 502
                                log.warning("VOD: %s: provider answered %s", play.name, resp.status_code)
                            _hard_close(resp)
                            resp = None
                            hold = play.give_back()
                            play.cond.notify_all()
                        else:
                            play.upstream = resp
                            if chained:   # where the redirects ended: the next move asks there (see _reopen)
                                went = [r.url for r in getattr(resp, "history", None) or ()][1:]
                                play.steps = (play.hold.line_id, went + [resp.url]) \
                                    if getattr(resp, "history", None) and resp.status_code == 206 else None
                                self._keep((play.provider_id, play.hold.line_id, play.item),
                                           play.steps[1] if play.steps else None)
                            hold = None
                    if hold is not None:
                        self.hub.vod_release(hold)
                    if resp is None:
                        continue
                    match = self._note(play, resp)
                    if play.steps and play.hold is not None and play.size:   # (the size is known now: kept with them)
                        self._keep((play.provider_id, play.hold.line_id, play.item), play.steps[1], play.size)
                    pos = int(match.group(1)) if match else 0   # a provider that ignores ranges sends from byte 0
                    reach = JOIN if match else READ_THROUGH
                    if pos + READ_THROUGH < need:   # ...and reading that far into it first would take too long: an error
                        log.warning("VOD: %s: provider ignores byte ranges", play.name)
                        self._close_upstream(play, resp)
                        resp = chunks = None
                        pos = None
                        with play.cond:
                            target.failed = 502
                            play.cond.notify_all()
                        continue
                    chunks = resp.iter_content(CHUNK)
                    brought = False
                    with play.cond:
                        for w in play.wants:   # the size is known now: requests reading to the end get theirs
                            if w.end is None and play.size is not None:
                                w.end = play.size - 1
                        play.cond.notify_all()
                play.at, play.reach = pos, reach
                play.reading = waited = time.monotonic()
                try:
                    chunk = next(chunks)
                except StopIteration:
                    chunk = b""
                except Exception:  # noqa: BLE001 - closed for a stop, or the provider dropped it
                    chunk = None
                play.reading = None
                if not play.stopped:
                    self.note_silence(play.provider_id, time.monotonic() - waited)   # sizes the read-ahead
                if not chunk:
                    moved = play.cut is resp   # closed by _leave_quiet to move it: no failure of any read
                    self._close_upstream(play, resp)
                    resp = chunks = None
                    pos = None
                    with play.cond:
                        # Dropped, or an answer that ended with nothing for anyone: tries are cleared only by bytes
                        # that reached a request, so a provider that answers and sends nothing cannot be asked again
                        # and again without end. (A read that simply ended, its bytes delivered, is no failure.)
                        play.cut = None
                        if moved:
                            pass
                        elif not play.stopped and (chunk is None or not brought):
                            if play.steps and len(play.steps[1]) > 1:   # this server is not asked again: the
                                play.steps = (play.steps[0], play.steps[1][:-1])   # step before hands out another
                            else:
                                play.steps = None
                            if play.hold is not None:
                                self._keep((play.provider_id, play.hold.line_id, play.item),
                                           play.steps[1] if play.steps else None)
                            tries += 1
                            if tries >= OPEN_TRIES:
                                target.failed = 502
                                tries = 0
                            else:
                                play.cond.wait(0.5 * tries)
                        play.cond.notify_all()
                    continue
                with play.cond:
                    at = pos
                    pos += len(chunk)
                    have = len(play.head)
                    if have < HEAD and at <= have < pos:
                        play.head += chunk[have - at:HEAD - at]
                    for w in play.wants:   # every request waiting at this position takes its share
                        if w.needs() and w.room(play.ahead) and at <= w.next < pos:   # (past its room: asks again later)
                            last = pos - 1 if w.end is None else min(pos - 1, w.end)
                            w.buf += chunk[w.next - at:last - at + 1]
                            w.next = last + 1
                            brought = True
                            play.may_move = True
                            tries = 0
                    play.fed = time.monotonic()
                    play.cond.notify_all()
        finally:
            if resp is not None:
                self._close_upstream(play, resp)
            with play.cond:
                if play.fetcher is threading.current_thread():
                    play.fetcher = None
                play.opening = False   # (whatever ended this thread: a line must never stay held by a dead open)
                hold = play.give_back()
                for w in play.wants:
                    if w.needs() and w.failed is None:
                        w.failed = 503   # the play ended: its requests end too
                play.cond.notify_all()
            if hold is not None:
                self.hub.vod_release(hold)

    def _take_line(self, play, provider, target):
        """A play that gave its line back wants the provider again. No free line: this read fails (the player asks
        again), as when it first opened."""
        hold = self.hub.vod_hold(provider["id"], "VOD: " + play.name, play.stop) if self.hub else None
        with play.cond:
            if play.stopped or hold is None:
                if hold is None:
                    target.failed = 503
                    play.cond.notify_all()
            else:
                play.hold, play.released = hold, False
                hold = None
                return True
        if hold is not None:
            self.hub.vod_release(hold)
        return False

    def _close_upstream(self, play, resp):
        _hard_close(resp)
        with play.cond:
            if play.upstream is resp:
                play.upstream = None
            hold = play.give_back()
            play.cond.notify_all()
        if hold is not None:
            self.hub.vod_release(hold)
