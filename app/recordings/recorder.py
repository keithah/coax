"""Recording a protected channel: one thread per recorded stream reads the source's playlists and saves the encrypted
segments exactly as sent, for every recording of that stream. Nothing is decrypted.

Lock order: Recorders._lock, then a reader's lock, then the store's.

Source addresses carry signed tokens: they stay in memory, and no log line has one or the text of an error that could.
"""
import copy
import hashlib
import logging
import math
import re
import threading
import time
import traceback
from contextlib import nullcontext
from urllib.parse import urljoin

from app import adbreaks, drmrelay
from app.recordings import emsg
from app.recordings import dash, hls
from app.recordings.store import Full

log = logging.getLogger("coax.recordings")

POLL = 4.0                  # seconds between playlist reads
NEWEST = 3                  # segments a recording starts with
WORKERS = 4                 # tracks saved at the same time: one request at a time fell behind a real source
AHEAD = 10                  # seconds the recordings that end may take from the others for their last segments
BATCH = 10                  # segments of one track per poll, so a long backlog cannot starve the other tracks
HOLD = 300                  # seconds a segment that does not come holds up its track before it is skipped
OPEN_FOR = 30               # seconds a recording stays open past its end while a playlist does not answer
UNREADABLE_FOR = 300        # seconds a playlist cannot be read before the recording stops
BEHIND_FOR = 20             # seconds of a lower numbering before it is a new one, not an old playlist from a cache
IDLE = 60                   # seconds without a new segment before the addresses are asked for again
ASK_MOST = 60               # seconds between two such requests, at most
DEADLINE = 20               # seconds across startup reads, or for one later request
STOP_WAIT = 5               # seconds stop() and close() wait for threads
MAX_PLAYLIST = 16 << 20     # hours of segments with several key systems
MAX_SEGMENT = 64 << 20
REDIRECTS = 5
PRIVATE = -1                # the status of an address that is not on the public internet, which is never fetched

NO_COPY = "this channel has no copy coax can record yet"
NO_FOLDER = "the recordings folder is not available"
UNREADABLE = "this channel's stream is in a form coax cannot record yet"
UNANSWERED = "this channel's stream did not answer, try again"
FULL = "the recordings disk is full"
SOURCE_FULL = "this channel's service is at its stream limit"
TRY_NEXT = (NO_COPY, UNREADABLE, UNANSWERED, SOURCE_FULL)   # what another stream of the channel may not have
LEFT_OUT = {"shared": "not every device can play", "fairplay": "FairPlay cannot play", "widevine": "Widevine cannot play"}
PLAYS_ON = {"shared": "", "fairplay": ", for Apple devices only", "widevine": ", not for Apple devices"}
LATE = "the end time passed while the stream was read, try again"

_SEQUENCE = re.compile(r"^#EXT-X-MEDIA-SEQUENCE:\s*(-?\d+)", re.MULTILINE)


class Refused(Exception):
    """Why a recording cannot start, in words for the user."""


class _Unreadable(Exception):
    """A playlist in a form hls.segments refuses."""


def fetch_source(url, provider, binary, deadline=None):
    """(status, body, final address) of one GET, the body as text for a playlist. Status 0 is no whole answer.
    The caller has checked url; redirects are followed by hand to check each of them too. Each connection goes to
    the address its own check resolved (netguard's _PublicAdapter), so a name that answers differently the second
    time cannot lead it into this network."""
    import requests
    import urllib3
    from app.netguard import _PublicAdapter
    from app.providers import net
    end = time.monotonic() + DEADLINE if deadline is None else deadline
    nothing = b"" if binary else ""
    resp, session = None, requests.Session()
    session.trust_env = False   # a proxy from the environment would look the name up itself, past the check
    session.mount("http://", _PublicAdapter())
    session.mount("https://", _PublicAdapter())
    try:
        resp = net.send("GET", url, provider, label="recording", deadline=end, follow=False, stream=True, session=session)
        for _ in range(REDIRECTS):
            if not resp.is_redirect:
                break
            url = urljoin(url, resp.headers["Location"])
            resp.close()
            if not drmrelay.public(url):
                return PRIVATE, nothing, url
            resp = net.send("GET", url, provider, label="recording", deadline=end, follow=False, stream=True,
                            session=session)
        if resp.is_redirect:
            return 0, nothing, url
        if resp.status_code != 200:
            return resp.status_code, nothing, resp.url
        body = net.read_body(resp, end, "recording", MAX_SEGMENT if binary else MAX_PLAYLIST)
        return 200, body if binary else body.decode("utf-8", "replace"), resp.url
    except (net.ProviderError, urllib3.exceptions.HTTPError, OSError, ValueError):
        return 0, nothing, url
    finally:
        if resp is not None:
            resp.close()
        session.close()


def _load_state(provider_id):
    from app.providers import fastchannels
    return fastchannels.load_state(provider_id)


def _playlist(fetch, url, provider):
    """(text, base address), or None when the address did not answer with a playlist."""
    status, text, base = fetch(url, provider, False)
    return (text, base) if status == 200 and text.lstrip("\ufeff \r\n").startswith("#EXTM3U") else None


def _apart(provider, entry):
    """Whether the source's Widevine stream is a DASH one beside, or without, the FairPlay one."""
    beside = entry.get("widevine") or entry
    return beside.get("manifest_kind") == "dash" and bool(drmrelay.addresses(provider, entry, hls.WIDEVINE))


def reach(row):
    """The order in which a channel's streams (rows of pvr.drm_sources) are tried: first one that can have a copy for
    every device, last one with FairPlay alone. The stored fields say it, so no source is asked."""
    if _apart(row[3], row[4]):
        return 1
    return 0 if drmrelay.addresses(row[3], row[4], hls.WIDEVINE) else 2


def source_copy(provider, entry, fetch, relay, clock=time, deadline=None):
    """(the source's address, what it is a copy for), or None when there is nothing coax can record. "shared": one HLS
    stream with both keys, for every device. "widevine": the DASH stream of a source that has the two apart, not for
    Apple devices; its address is None when FastChannels serves the manifest itself. "fairplay": Apple devices only, for
    a source known to have nothing else coax can read. Refused or RelayError when the source does not answer, ValueError
    when it cannot be read."""
    limit = deadline

    def probe(url, source, binary):
        if limit is None:
            return fetch(url, source, binary)
        if time.monotonic() >= limit:
            raise Refused(UNANSWERED)
        result = fetch(url, source, binary, deadline=limit)
        if time.monotonic() >= limit:
            raise Refused(UNANSWERED)
        return result

    def manifest(found):
        if limit is None:
            return relay.manifest(provider, found)
        if time.monotonic() >= limit:
            raise Refused(UNANSWERED)
        result = relay.manifest(provider, found, deadline=limit)
        if time.monotonic() >= limit:
            raise Refused(UNANSWERED)
        return result

    if not _apart(provider, entry):
        found = _hls_copy(provider, entry, probe, manifest)
        if found and found[1] == hls.FAIRPLAY and "widevine" not in entry:   # {}: it has none; missing: not known yet
            raise Refused(UNANSWERED)
        return found
    # Leave the alternate DASH stream five seconds if the shared HLS probe stalls.
    if deadline is not None:
        limit = deadline - 5
    try:
        found = _hls_copy(provider, entry, probe, manifest, shared_only=True)
    except (Refused, drmrelay.RelayError, ValueError):
        found = None    # Widevine's stream may do better
    limit = deadline
    if found:
        return found
    try:
        found = _dash_copy(provider, entry, probe, manifest, clock)
    except ValueError:
        found = _hls_copy(provider, entry, probe, manifest)
        if found is None:
            raise
    return found or _hls_copy(provider, entry, probe, manifest)


def _dash_copy(provider, entry, fetch, manifest, clock):
    url = manifest(drmrelay.addresses(provider, entry, hls.WIDEVINE))
    if isinstance(url, bytes):
        text, base, url = url.decode("utf-8", "replace"), "", None
    else:
        status, text, base = fetch(url, provider, False)
        if status != 200:
            raise Refused(UNANSWERED)
    try:
        dash.location(text, base)
    except ValueError:      # an error page, say
        raise Refused(UNANSWERED) from None
    listed = dash.tracks(text, base)
    if not listed:          # all in the clear, as in an ad break: it does not say how the program is protected
        raise Refused(UNANSWERED)
    for track in listed:
        _target, segments = dash.playlist(text, base, track["url"], clock.time())
        if not segments:
            raise Refused(UNANSWERED)
        if not all(hls.plays(segment["keys"], bool(segment["map"]), hls.WIDEVINE) for segment in segments):
            return None
        last = next((segment for segment in reversed(segments) if segment["keys"]), None)
        if last and dash.lacks_data(last["keys"]):
            status, init, _ = fetch(last["map"], provider, True)
            if status != 200:
                raise Refused(UNANSWERED)
            dash.with_pssh(last["keys"], init)      # ValueError when it is not there either
    return (url, hls.WIDEVINE) if any(track["kind"] == "video" for track in listed) else None


def _hls_copy(provider, entry, fetch, manifest, shared_only=False):
    """source_copy() of the stream FairPlay plays. shared_only: None as soon as a track is seen to lack Widevine."""
    found = drmrelay.addresses(provider, entry, hls.FAIRPLAY)
    if not found:
        return None
    shared = bool(drmrelay.addresses(provider, entry, hls.WIDEVINE))
    url = manifest(found)
    if isinstance(url, bytes):   # a manifest FastChannels serves itself is DASH: no copy to save
        return None
    master = _playlist(fetch, url, provider)
    if master is None:
        raise Refused(UNANSWERED)
    listed, read = [track for track in hls.tracks(*master) if track["url"]], set()
    for track in listed:
        if (track["kind"], track["url"]) in read:   # a master lists a quality level once for each audio group
            continue
        read.add((track["kind"], track["url"]))
        media = _playlist(fetch, track["url"], provider)
        if media is None:
            raise Refused(UNANSWERED)
        segments = hls.segments(*media)
        groups = {(segment["keys"], bool(segment["map"])) for segment in segments if hls.protected(segment["keys"])}
        # Nothing listed yet says nothing about its keys; clear sound beside protected pictures plays everywhere.
        if not segments or not all(hls.plays(keys, fmp4, hls.FAIRPLAY) for keys, fmp4 in groups) \
                or (track["kind"] == "video" and not groups):
            return None
        shared = shared and all(hls.plays(keys, fmp4, "shared") for keys, fmp4 in groups)
        if shared_only and not shared:
            return None
    if not any(track["kind"] == "video" for track in listed):
        return None
    return url, "shared" if shared else hls.FAIRPLAY


def _since(track, name, now):
    """When this trouble began: now, unless it is noted already."""
    if getattr(track, name) is None:
        setattr(track, name, now)
    return getattr(track, name)


class _Track:
    """One track's place in the source. Segments are known by their media sequence number, which is also the number in
    the file name: addresses change with their tokens, and a restarted coax goes on from the last row."""

    def __init__(self, track_id, now, last=None, through=0.0):
        self.id = track_id
        self.marks = None
        self.history_tags = None
        self.url = None         # None until a master lists this track
        self.last = last        # the number of the last segment saved
        self.through = through  # about when that segment ended on the source
        self.ends = {}          # number -> about when it ended, of the segments last listed
        self.offset = 0         # file number minus the source's, once the source has started over
        self.gap = False        # the next segment does not follow the last one
        self.init = ("", "", b"")   # (address, file name, bytes) of the init segment last read
        self.saved_at = now     # when a segment was last saved or left out
        self.held = (None, 0)   # (number, since when) of a segment that does not come
        self.pending = []       # what new() gave at the last poll, saved or not
        self.behind = self.unreadable = None   # since when the numbering is lower, or the playlist cannot be read
        self.known = []         # dash.first_number's: the segments last listed, of a DASH track
        self.stale = None       # since when a DASH track's manifest ends before those
        self.before = None      # ("zero", init file) of a DASH track's last segment saved
        self.target = 0         # the source's target duration, once it is kept with the track

    def new(self, text, segments, now):
        """[(number, segment, about when it ended)] of the segments not saved yet, oldest first."""
        ends, left = [], sum(segment["duration"] for segment in segments)
        for segment in segments:
            left -= segment["duration"]
            ends.append(now - left)
        sequence = _SEQUENCE.search(text)
        first = (int(sequence.group(1)) if sequence else 0) + self.offset
        newest = first + len(segments) - 1
        if not segments:
            return []
        if self.last is None or newest >= self.last:   # listed again later, a segment did not end later
            ends = [min(end, self.ends.get(first + i, end)) for i, end in enumerate(ends)]
        if self.last is not None and first <= self.last + 1 <= newest + 1:
            self.behind = None
            self.ends = dict(enumerate(ends, first))
            return [(first + i, segments[i], ends[i]) for i in range(self.last + 1 - first, len(segments))]
        if self.last is None:
            at = max(0, len(segments) - NEWEST)
        elif newest < self.last and now - _since(self, "behind", now) < BEHIND_FOR:
            return []
        else:
            # The window moved past what is saved, or the source numbers anew: only the time says what is new.
            at = next((i for i, end in enumerate(ends) if end > self.through), len(segments) - 1)
            if newest < self.last:
                self.offset += self.last + 2 - (first + at)
                first = self.last + 2 - at
            self.gap, self.behind = True, None
        self.ends = dict(enumerate(ends, first))
        self.last, self.through = first + at - 1, ends[at] - segments[at]["duration"]
        return [(first + i, segments[i], ends[i]) for i in range(at, len(segments))]


class _Member:
    """One recording that a reader feeds."""

    def __init__(self, rec):
        self.id, self.start, self.end = rec["id"], rec["start"], rec["end"]
        self.joined = rec["start"]      # what ended by then is not part of it; -inf: it began with the reader
        self.listed = {track["id"] for track in rec["tracks"]}
        self.last, self.keys = {}, {}   # track id -> the number and the key lines of its last segment here
        self.mpd = {}
        self.dates = {}                 # last confirmed HLS ranges written per track
        self.inits = set()              # the init segments put in its folder
        self.known = (set(rec["systems"]), set(rec["key_ids"]), rec.get("rotating", False))
        self.written = self.known       # what recording.json has of it


class _Reader:
    """One recorded stream. poll_once() is the whole of its work; the thread only waits between calls."""

    def __init__(self, recorders, recs, url, provider, entry):
        self.owner, self.store = recorders, recorders.store
        self.members, self.name = [_Member(rec) for rec in recs], recs[0]["channel"]["name"]   # replaced, never changed
        self.provider_id, self.stream = recs[0]["provider"], recs[0]["stream"]
        self.url = url         # the source address start() got, used once: a second ask could be a second stream
        self.stopped = threading.Event()
        self.thread = None
        self.provider, self.entry = provider, entry   # None after a restart, until _ask looks them up
        self.copy = recs[0]["copy"]     # hls.COPIES: only the keys of its systems count
        self.dash_seen = False
        self.address = self.manifest = None     # of a DASH source: its address, and the manifest _ask read
        self.stored = []                # the tracks as every recording lists them
        for track in (track for rec in recs for track in rec["tracks"]):
            if track["id"] not in [other["id"] for other in self.stored]:
                self.stored.append(track)
        self.tracks = None              # the _Tracks with a playlist, once read from the store
        self.ask, self.ask_at, self.ask_wait = True, 0.0, POLL
        self.troubles, self.clean = set(), True
        # Tracks are saved side by side and recordings come and go: what is read and then changed goes under it.
        self.lock = threading.RLock()
        self.timed = None               # whether every playlist says when its segments start, once they are read
        self.told = False               # the warning about an address inside this network, once per reader
        self.left_out = False           # the warning about segments not every device can play, once per reader

    @property
    def end(self):
        """The latest end of its recordings."""
        return max((member.end for member in self.members), default=0)

    @property
    def id(self):
        return ", ".join(member.id for member in self.members)

    def join(self, rec):
        with self.lock:
            self.members = self.members + [_Member(rec)]

    def leave(self, member_id):
        """Nothing is written to the recording after this."""
        with self.lock:
            self.members = [member for member in self.members if member.id != member_id]

    def _each(self, write):
        """write(member) for every recording. One that was deleted meanwhile leaves, which is no trouble of the others."""
        for member in self.members:
            try:
                write(member)
            except KeyError as error:
                if error.args != (member.id,):
                    raise
                self.leave(member.id)

    def _fetch(self, url, provider, binary):
        answer = self.owner.fetch(url, provider, binary)
        if answer[0] == PRIVATE and self._once("told"):
            log.warning("recording %s (%s): the source named an address inside this network", self.id, self.name)
        return answer

    def _once(self, flag):
        """Whether this warning has not been given yet. It has now."""
        with self.lock:
            first = not getattr(self, flag)
            setattr(self, flag, True)
        return first

    def _trouble(self, text):
        """Logged once until a poll without trouble."""
        self.clean = False
        with self.lock:
            if text in self.troubles:
                return
            self.troubles.add(text)
        log.warning("recording %s (%s): %s", self.id, self.name, text)

    def poll_once(self):
        """Seconds until the next poll, None when no recording is left."""
        try:
            wait = self._step()
        except Exception as error:  # noqa: BLE001 - nothing ends a recording but its end; tried again at the next poll
            self._failed(error)
            wait = POLL
        if self.stopped.is_set() or (not self.members and self.owner._retire(self)):
            return None
        return wait

    def _failed(self, error):
        at = traceback.extract_tb(error.__traceback__)[-1]
        self._trouble("%s in %s, trying again" % (type(error).__name__, at.name))

    def _step(self):
        self.clean = True
        self._refresh()
        if not self.members:
            return 0
        now, backlog = self.owner.clock.time(), math.inf
        due = {member.id: member.end for member in self.members if now >= member.end}
        self.unread = True   # until _poll has read every playlist
        try:
            backlog = self._poll()
        except Full:
            return self._finish({member.id: None for member in self.members}, "stopped", FULL)
        except _Unreadable:
            return self._finish({member.id: None for member in self.members}, "stopped", UNREADABLE)
        except Exception as error:  # noqa: BLE001 - a failing source must not keep an ended recording open
            self._failed(error)
        if self.stopped.is_set():
            return None
        if self.clean:
            self.troubles.clear()
        # A playlist that failed says nothing of what is left to save: what the source listed meanwhile is still there
        # a poll later, so the end waits for it, OPEN_FOR at most.
        now = self.owner.clock.time()   # a slow poll may have used up the grace period
        ending = {member_id: end for member_id, end in due.items()
                  if backlog >= end and not (self.unread and now < end + OPEN_FOR)}
        try:
            self._tail([member for member in self.members if member.id in ending])
        except Full:
            return self._finish({member.id: None for member in self.members}, "stopped", FULL)
        if self.stopped.is_set():
            return None
        self._finish(ending, "done")
        if backlog < self.end:
            return 0
        now = self.owner.clock.time()
        return min([POLL] + [max(0, member.end - now) for member in self.members if member.id not in due])

    def _tail(self, members):
        """The recordings that end take what is listed from before their end and not saved yet, as they would alone. A
        segment that does not come holds the others back, and a playlist can have moved past the rest by then."""
        began = self.owner.clock.time()
        try:
            self._side_by_side([(members, track, began) for track in self.tracks or () if members and track.pending],
                               self._ahead)
        except Full:
            raise
        except Exception as error:  # noqa: BLE001 - as in _step: trouble must not keep an ended recording open
            self._failed(error)

    def _ahead(self, members, track, began):
        ahead, end = copy.copy(track), max(member.end for member in members)   # the reader's own place stays
        for number, segment, ended in track.pending:
            if number <= ahead.last:
                continue
            now = self.owner.clock.time()
            if ahead.through >= end or self.stopped.is_set() or not any(member in self.members for member in members) \
                    or now - max(end, ahead.saved_at) >= HOLD \
                    or (now - began >= AHEAD and len(self.members) > len(members)):
                break   # as _save_new gives up; sooner while others go on, whose tracks wait for this
            got = hls.plays(segment["keys"], bool(segment["map"]), self.copy) and self._body(ahead, segment)
            if got:
                with self.lock:
                    self._each(lambda other: other in members and self._keep(other, ahead, number, *got, ended))
                ahead.saved_at, ahead.before = self.owner.clock.time(), self._place(ahead, got[0])
            ahead.last, ahead.through, ahead.gap = number, ended, not got

    def _refresh(self):
        """Reads the ends as they are now. One that cannot be read goes on as it was last known, beside others."""
        errors = []
        with self.lock:
            for member in self.members:
                try:
                    rec = self.store.get(member.id)
                except (OSError, ValueError) as error:
                    errors.append(error)
                    continue
                if rec is None or rec["state"] != "recording":
                    self.leave(member.id)
                else:
                    member.end = rec["end"]
        if errors and len(errors) == len(self.members):
            raise errors[0]
        if errors:
            self._failed(errors[0])

    def _finish(self, ends, state, reason=""):
        """Ends these recordings (id -> the end it was judged by). One the store refuses is tried again later."""
        for member_id, end in ends.items():
            try:
                self.owner._finish(member_id, state, reason, end)
            except (OSError, ValueError) as error:
                self._failed(error)
        return POLL

    def _look_up(self):
        """The provider and the channel's entry as FastChannels has them now, or the last ones known."""
        provider = next((p for p in self.owner.config_get().get("providers") or [] if p.get("id") == self.provider_id),
                        None)
        if provider:
            self.provider = provider
            self.entry = _load_state(self.provider_id)["resolved"].get(self.stream) or self.entry

    def _poll(self):
        """Reads every playlist, then saves what is new. The time up to which everything is saved when there is more to
        save right away, else infinity."""
        if self.tracks is None:
            self.tracks = [self._track(track["id"]) for track in self.stored if track.get("url") != ""]
        for track in self.tracks:
            track.pending = []
        asked = self.ask and self._ask()
        with self.lock:
            self._each(self._list)
            if all(track.last is None for track in self.tracks):   # nothing read yet: these all start with NEWEST
                for member in self.members:
                    member.joined = -math.inf
        failed, new = not self.tracks, []
        manifest, self.manifest = self.manifest, None   # what _ask has just read
        if self.copy == hls.WIDEVINE and not asked:     # at every poll, however seldom the addresses are asked for
            manifest = self._read_manifest()
        if manifest and self.owner.history and not self.dash_seen and adbreaks.dash_cues(manifest[0].encode()):
            self.owner.history.note((self.provider_id, self.stream), "dash-scte35")
            self.dash_seen = True
        for track in self.tracks:
            if self.stopped.is_set():
                return math.inf
            media = manifest if track.url else None
            if self.copy != hls.WIDEVINE:
                media = _playlist(self._fetch, track.url, self.provider) if track.url else None
            if media is None:
                failed, track.unreadable, track.behind = True, None, None
                self._trouble("the playlist of %s did not answer, trying again" % track.id)
                continue
            # Video already parses cues in _mark. Audio can carry its own
            # markers, so recheck it only when the marker tags change.
            if self.copy != hls.WIDEVINE and self.owner.history and not track.id.startswith("v"):
                tags = tuple(line for line in media[0].splitlines()
                             if line.startswith("#") and any(k in line for k in ("CUE-", "DATERANGE", "SCTE35")))
                if tags and tags != track.history_tags:
                    self.owner.history.manifest((self.provider_id, self.stream), media[0])
                track.history_tags = tags
            try:
                text, segments = self._read(track, media)
            except ValueError:
                now = self.owner.clock.time()
                if now - _since(track, "unreadable", now) >= UNREADABLE_FOR:
                    raise _Unreadable() from None
                failed = True
                self._trouble("the playlist of %s cannot be read, trying again" % track.id)
                continue
            track.unreadable = None
            target = not track.target and hls.target(text)
            if target:
                with self.lock:
                    kept = next(other for other in self.stored if other["id"] == track.id)
                    target = kept.setdefault("target", target)   # a recording that joins later gets it too
                    self._each(lambda member: self.store.set_target(member.id, track.id, target))
                track.target = target   # after the write: one that failed is tried again
            new.append((track, text, segments))
        if self.copy != hls.WIDEVINE and new:
            # Start times for every track or for none: Kodi waited for good where just one had them (see renditions.TAGS).
            if self.timed is None:
                self.timed = all("at" in segment for _, _, segments in new for segment in segments[-NEWEST:])
            if not self.timed:
                for segment in (segment for _, _, segments in new for segment in segments):
                    segment.pop("at", None)
        now = self.owner.clock.time()   # one for all tracks: a recording that joins meanwhile starts them at one place
        new = [(track, track.new(text, segments, now)) for track, text, segments in new]
        for track, pending in new:
            track.pending = pending
        more = self._side_by_side(new)
        now = self.owner.clock.time()
        self.unread = failed
        self.ask = failed or any(now - track.saved_at >= IDLE for track in self.tracks)
        if not self.ask:
            self.ask_at, self.ask_wait = 0.0, POLL
        return min(more, default=math.inf)

    def _mark(self, track, text, segments):
        """Only the timed part actually kept in each segment, even on undated HLS."""
        sequence = _SEQUENCE.search(text)
        first = int(sequence.group(1)) if sequence else 0
        marks = track.marks
        if marks is None or marks.last is None or not first <= marks.last + 1 <= first + len(segments):
            # A gap loses cue continuity, but an ID-only return can still close a dated break.
            ranges = marks.ranges if marks and marks.last is not None and first > marks.last else {}
            history = self.owner.history
            feed = self.provider_id, self.stream
            marks = track.marks = adbreaks.admarks.Marks(observe=(lambda kind: history.note(feed, kind)) if history else None)
            marks.ranges = ranges
        try:
            dates = marks.playlist([line.strip() for line in text.splitlines()],
                                   [{"n": first + i, "d": s["duration"]} for i, s in enumerate(segments)], planned=False, retain=adbreaks.NEAR)
        except (ValueError, ArithmeticError, OSError, LookupError, TypeError):
            track.marks = None
            return
        if dates:
            def remember(member):
                if track.id in member.last and dates != member.dates.get(track.id):
                    try:
                        self.store.add_dates(member.id, track.id, dates)
                        member.dates[track.id] = dates
                    except (OSError, ValueError, TypeError) as error:
                        self._failed(error)

            with self.lock:
                self._each(remember)
        for i, segment in enumerate(segments):
            length = segment["duration"]
            cues, dated = [], []
            for start, end, _, *kind in marks.of.get(first + i, ()):
                if kind and kind != ["cue"]:  # planned ends cannot support a recording skip
                    continue
                if end is not None and max(0, start) < min(length, end) and end - start <= adbreaks.admarks.LONGEST:
                    (cues if kind == ["cue"] else dated).append([max(0, start), min(length, end)])
            if cues or dated:
                segment["ads"] = cues + dated
            if dated and "at" in segment:
                # The timeline can lose its dates when the audio track is undated.
                segment["dated_ads"] = [segment["at"], len(cues)]

    def _read(self, track, media):
        """(the playlist, its segments) of one track. A DASH one's playlist is just what is asked of it later."""
        if self.copy != hls.WIDEVINE:
            segments = hls.segments(*media)
            if track.id.startswith("v"):
                self._mark(track, media[0], segments)
            return media[0], segments
        events = []
        target, segments = dash.playlist(*media, track.url, self.owner.clock.time(), events)
        first = dash.first_number(segments, track.known)
        if segments and track.known and segments[-1]["at"] < track.known[-1][1] - dash.EDGE:
            # An old manifest from a cache says nothing about the numbers, unless the source has set its clock back.
            now = self.owner.clock.time()
            if now - _since(track, "stale", now) < BEHIND_FOR:
                return self._numbered(target, first), []
            track.gap = True
        track.stale = None
        if events:
            def remember(member):
                if events != member.mpd.get(track.id):
                    try:
                        self.store.add_mpd(member.id, track.id, events)
                        member.mpd[track.id] = events
                    except (OSError, ValueError, TypeError) as error:
                        self._failed(error)

            with self.lock:
                self._each(remember)
        if segments:
            track.known = [(first + i, segment["at"], segment["duration"]) for i, segment in enumerate(segments)]
        return self._numbered(target, first), segments

    @staticmethod
    def _numbered(target, first):
        return "#EXTM3U\n#EXT-X-TARGETDURATION:%d\n#EXT-X-MEDIA-SEQUENCE:%d" % (target, first)

    def _source(self, system):
        """The source's address for one key system, its manifest (bytes) when FastChannels serves it, or None."""
        found = self.entry and drmrelay.addresses(self.provider, self.entry, system)
        try:
            return self.owner.relay.manifest(self.provider, found) if found else None
        except drmrelay.RelayError as error:   # its text never has an address
            self._trouble(str(error))
            return None

    def _read_manifest(self):
        """(text, address) of a DASH source's manifest as it is now, or None. One that FastChannels serves itself has no
        address and is asked of it every time."""
        url = self.address or self._source(hls.WIDEVINE)
        if not url or isinstance(url, bytes):
            return (url.decode("utf-8", "replace"), "") if url else None
        status, text, base = self._fetch(url, self.provider, False)
        try:
            self.address = status == 200 and dash.location(text, base) or url
        except ValueError:
            return None
        return (text, base) if status == 200 else None

    def _side_by_side(self, new, save=None):
        """_save_new (or save) of every track, WORKERS at a time; the first error is raised once every thread is back. The
        threads are daemons (a pool's are not): one still in a request at exit never holds coax up."""
        todo, more, errors = list(new), [], []

        def work():
            while todo and not errors:
                try:
                    pair = todo.pop()
                except IndexError:   # another thread took the last one
                    return
                try:
                    more.append((save or self._save_new)(*pair))
                except BaseException as error:  # noqa: BLE001 - raised below, in the reader's own thread
                    errors.append(error)
        threads = [threading.Thread(target=work, daemon=True) for _ in range(min(WORKERS, len(new)))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        if errors:
            raise errors[0]
        return more

    def _list(self, member):
        """The recording lists every track the reader has."""
        for track in self.stored:
            if track["id"] not in member.listed:
                self.store.add_track(member.id, track)
                member.listed.add(track["id"])

    def _track(self, track_id):
        """The track's place: after the newest segment that any of the recordings has."""
        last, through = None, 0.0
        for member in self.members:
            rows = self.store.rows(member.id, track_id)
            if rows:
                number = int(rows[-1]["file"].rpartition("-")[2].partition(".")[0])
                member.last[track_id], member.keys[track_id] = number, rows[-1]["keys"]
                ended = member.start + sum(row["duration"] for row in rows[NEWEST:])
                if last is None or (number, ended) > (last, through):
                    last, through, newest = number, ended, rows[-1]
        track = _Track(track_id, self.owner.clock.time(), last, through)
        if last is not None and "zero" in newest:
            track.known, track.before = [(last, newest["at"], newest["duration"])], (newest["zero"], newest["map"])
        return track

    def _ask(self):
        """Asks FastChannels for the source's addresses, less and less often while that does not help. Whether it did."""
        now = self.owner.clock.time()
        if now < self.ask_at:
            return False
        self.ask_at, self.ask_wait = now + self.ask_wait, min(2 * self.ask_wait, ASK_MOST)
        url, self.url = self.url, None
        if not url:
            self._look_up()
        if self.copy == hls.WIDEVINE:
            before, self.address = self.address, url
            self.manifest = self._read_manifest()
            self.address = self.address or (None if self.manifest else before)
            try:
                listed = dash.tracks(*self.manifest) if self.manifest else []
            except ValueError:
                listed = []
        else:
            url = url or self._source(hls.FAIRPLAY)
            master = _playlist(self._fetch, url, self.provider) if url and not isinstance(url, bytes) else None
            listed = hls.tracks(*master) if master else []
        if not listed:
            self._trouble("the source gave no playlist, trying again")
            return True
        if all(track.last is None for track in self.tracks):
            known = {track["id"] for track in self.stored}
            for track in listed:
                if track["id"] not in known:
                    kept = {key: track[key] for key in ("id", "kind", "line")}
                    if not track["url"]:
                        kept["url"] = ""
                    with self.lock:
                        self.stored.append(kept)
                    if track["url"]:
                        self.tracks.append(_Track(track["id"], now))
        self._address(listed)
        return True

    def _address(self, listed):
        """Gives each track its playlist: the one with its own line first, the master may list them in a new order."""
        left = [track for track in listed if track["url"]]
        lines = {track["id"]: track["line"] for track in self.stored}
        tracks = list(self.tracks)
        for same in (lambda track, other: lines[track.id] == other["line"],
                     lambda track, other: track.id == other["id"]):
            for track in list(tracks):
                found = next((other for other in left if track.id[0] == other["id"][0] and same(track, other)), None)
                if found:
                    track.url = found["url"]
                    left.remove(found)
                    tracks.remove(track)

    def _save_new(self, track, new):
        """Saves the next few segments in order. When there are more to save right away, about when the last one ended,
        else infinity."""
        for number, segment, ended in new[:BATCH]:
            if track.through >= self.end:
                return math.inf
            if not hls.plays(segment["keys"], bool(segment["map"]), self.copy):
                self._leave_out(track, number, ended)
                continue
            if self._save(track, number, segment, ended):
                continue
            if self.stopped.is_set():
                return math.inf
            now = self.owner.clock.time()
            if track.held[0] != number:
                track.held = (number, now)
            if now < self.end:
                if now - track.held[1] < HOLD:
                    return math.inf
            elif now - max(self.end, track.saved_at) >= HOLD:   # nothing comes any more: the recording has to end
                return math.inf
            track.last, track.through, track.gap = number, ended, True
        return track.through if len(new) > BATCH else math.inf

    def _leave_out(self, track, number, ended):
        """Goes on after a segment that the copy's key systems cannot play."""
        if self._once("left_out"):
            log.warning("recording %s (%s): segments that %s are left out", self.id, self.name, LEFT_OUT[self.copy])
        track.last, track.through, track.gap = number, ended, True
        track.saved_at = self.owner.clock.time()   # the source is not idle, new addresses would not help

    def _get(self, track, url):
        """The bytes at a source address, or None. Also None once stopped: nothing is written after that."""
        if self.stopped.is_set():
            return None
        status, body, _ = self._fetch(url, self.provider, True)
        if self.stopped.is_set():
            return None
        if status == PRIVATE:   # already logged
            self.clean = False
            return None
        if status != 200 or not body:
            self._trouble("a segment of %s did not come (HTTP %d), trying again" % (track.id, status))
            return None
        return body

    def _body(self, track, segment):
        """(the segment as it is kept, its bytes), after its init segment when that is a new one. None when either does not
        come, False when nothing could play it."""
        if segment["map"] and segment["map"] != track.init[0]:
            body = self._get(track, segment["map"])
            if body is None:
                return None
            track.init = (segment["map"], "%s-init-%s.mp4" % (track.id, hashlib.sha1(body).hexdigest()[:8]), body)
        if segment["map"]:
            try:
                segment = dict(segment, keys=dash.with_pssh(segment["keys"], track.init[2]))
            except ValueError:      # no data for its key
                track.init = ("", "", b"")      # read again for the next one
                return False
        body = self._get(track, segment["url"])
        if body is None:
            return None
        place, before = self._place(track, segment), track.before
        # a new period can be the first thing listed, with nothing before it to tell
        if place and before and (abs(place[0] - before[0]) > dash.EDGE or place[1] != before[1]):
            segment = dict(segment, discontinuity=True)
        return segment, body

    @staticmethod
    def _place(track, segment):
        """What tells one period of a DASH source from the next, see _Track.before."""
        return (segment["zero"], track.init[1] if segment["map"] else "") if "zero" in segment else None

    def _save(self, track, number, segment, end):
        """Whether the segment is done with: on disk, with a row in every recording it is part of, or left out."""
        got = self._body(track, segment)
        if got is False:
            self._leave_out(track, number, end)
            return True
        if got is None:
            return False
        segment, body = got
        if track.id.startswith("v") and "zero" in segment:
            events = emsg.events(body, segment)
            if events:
                segment = dict(segment, emsg=events)
        with self.lock:
            self._each(lambda member: self._keep(member, track, number, segment, body, end))
            track.last, track.through, track.gap, track.before = number, end, False, self._place(track, segment)
        track.saved_at = self.owner.clock.time()
        return True

    def _keep(self, member, track, number, segment, body, ended):
        """Puts the segment in one recording, if it ends after the recording joined and begins before its end."""
        before, held = member.last.get(track.id), member.keys.get(track.id)
        if ended <= member.joined or track.through >= member.end \
                or (before is not None and before >= number):   # there from a try cut short
            return
        # shortcut: packed AC-3 is named .aac too; look at its sync word if a player minds the content type.
        ending = "mp4" if segment["map"] or self.copy != hls.FAIRPLAY else "ts" if body[:1] == b"G" else "aac"
        name, init, keys = "%s-%d.%s" % (track.id, number, ending), "", list(segment["keys"])
        systems, key_ids, rotating = member.known
        plays = hls.systems(segment["keys"], bool(segment["map"]))
        if segment["map"]:
            _, init, init_body = track.init
            if init not in member.inits:
                self._put(member, init, init_body, [other for other in self.members if init in other.inits])
                member.inits.add(init)
            key_ids = key_ids | set(hls.key_ids(init_body))
        self._put(member, name, body, [other for other in self.members if other.last.get(track.id) == number])
        known = (systems | (plays & hls.COPIES[self.copy]), key_ids,
                 rotating or (held is not None and held != keys))
        member.known = known
        if known != member.written:
            try:
                self.store.update(member.id, systems=sorted(known[0]), key_ids=sorted(known[1]),
                                  **({"rotating": True} if known[2] else {}))
                member.written = known
            except (OSError, ValueError) as error:   # as in _refresh: beside the others, written with a later segment
                self._failed(error)
        self.store.append(member.id, track.id, {
            "file": name, "duration": segment["duration"], "keys": keys, "map": init,
            "discontinuity": segment["discontinuity"] or track.gap or number != track.last + 1
            or before not in (None, number - 1), **{key: segment[key] for key in ("at", "zero", "ads", "emsg", "dated_ads") if key in segment}})
        member.last[track.id], member.keys[track.id] = number, keys

    def _put(self, member, name, body, having):
        """The file in the recording's folder: the one another recording has, else written."""
        for other in having:
            try:
                return self.store.link(other.id, member.id, name)
            except KeyError as error:
                if error.args != (other.id,):   # else the other one was deleted, and its file with it
                    raise
        self.store.write(member.id, name, body)


def _show(program):
    """What tells one program on a channel from the next."""
    return (program or {}).get("start")


class Recorders:
    """The recordings in progress. One Store and one Relay, shared by every thread."""

    def __init__(self, store, relay, config_get, fetch=None, clock=time, history=None):
        self.history = history
        self.store, self.relay, self.config_get = store, relay, config_get
        self._fetch, self.clock = fetch or fetch_source, clock
        self._lock = threading.Lock()
        self._settled = threading.Condition(self._lock)   # a stream has left _starting
        self._running = {}       # (provider id, stream id) -> _Reader
        self._starting = set()   # (channel uid, provider id, stream id) being looked at by start()
        self._closed = False
        self._pruner = None
        self._pending = []
        self.ended = None        # ended(rec): told how a recording ended, including a manual stop only if retention removed it

    def prune(self):
        """Coalesce finishes while a scan runs. A slow recordings share must not stall the reader."""
        with self._lock:
            self._queue_locked(None, False)

    def _queue_locked(self, notice, only_if_removed):
        """The worker must see a completion before it can retire and forget what it removed."""
        try:
            limits = self.config_get().get("recorder") or {}
            if limits.get("keep_days") or limits.get("max_gb"):
                if not self._pruner:
                    worker = threading.Thread(target=self._prune, name="recording-cleanup", daemon=True)
                    worker.start()
                    self._pruner = worker
                self._pending.append((notice, only_if_removed))
                return True
        except Exception as error:  # noqa: BLE001 - live TV goes on without cleanup
            log.warning("cannot schedule recording cleanup: %s", type(error).__name__)
        return False

    def _prune(self):
        # A scan can delete a recording whose notice arrived after we took this batch.
        removed = set()
        while True:
            with self._lock:
                if not self._pending:
                    self._pruner = None
                    return
                pending, self._pending = self._pending, []
            try:
                limits = self.config_get().get("recorder") or {}
                for rec in self.store.prune(limits.get("keep_days") or 0, limits.get("max_gb") or 0, self.clock.time()):
                    removed.add(rec["id"])
                    log.info("recording %s (%s) deleted to keep within the limits in Settings", rec["id"], rec["channel"]["name"])
            except Exception as error:  # noqa: BLE001 - a recording ends and live TV goes on without it
                log.warning("cannot delete old recordings: %s", type(error).__name__)
            for rec, only_if_removed in pending:
                if rec:
                    if rec["id"] in removed:
                        removed.discard(rec["id"])
                        self._notify(dict(rec, removed_by_limit=True))
                    elif not only_if_removed:
                        self._notify(rec, check=True)

    def _notify(self, rec, check=False):
        try:
            if not check or self.store.get(rec["id"]):
                self.ended(rec)
        except Exception as error:  # noqa: BLE001 - telling must never break a recording
            log.warning("cannot tell how recording %s ended: %s", rec["id"], type(error).__name__)

    def fetch(self, url, provider, binary, deadline=None):
        """Every read of the source: a playlist must not make coax read its own network and serve that to a user."""
        if not drmrelay.public(url):
            return PRIVATE, b"" if binary else "", url
        if deadline is not None and self._fetch is fetch_source:
            return fetch_source(url, provider, binary, deadline)
        return self._fetch(url, provider, binary)

    def start(self, owner, channel, provider, entry, stream_id, end, program=None, claim=lambda take: take() is None,
              profile=None):
        """(the recording, whether it is a new one), or Refused. The same program of the same channel again, from whatever
        service, is the recording there is, with the later end; any other on a stream being recorded is a new one on the
        same reader. Only a new reader is one more stream on the source, so only that asks claim(take): take() when the
        source has room for it, else False."""
        wanted = (provider["id"], str(stream_id))
        starting = (channel["uid"], *wanted)
        if not self.store.usable():
            raise Refused(NO_FOLDER)
        if self.store.full():
            raise Refused(FULL)
        with self._lock:
            # Also a start of the channel from another service: it can turn out to be this very recording.
            while any(other[0] == starting[0] or other[1:] == wanted for other in self._starting):
                self._settled.wait()
            found = self._join(wanted, owner, channel, end, program, profile)
            if found:
                return found
            if not claim(lambda: self._starting.add(starting)):
                raise Refused(SOURCE_FULL)
        try:
            try:
                # Share one deadline across the master, tracks and any alternate manifests.
                deadline = time.monotonic() + DEADLINE

                found = source_copy(provider, entry, self.fetch, self.relay, self.clock, deadline)
            except drmrelay.RelayError as error:
                log.warning("cannot record %s: %s", channel["name"], error)   # its text never has an address
                raise Refused(UNANSWERED) from None
            except ValueError:
                raise Refused(UNREADABLE) from None
            if found is None:
                raise Refused(NO_COPY)
            with self._lock:
                rec = self._create(wanted, owner, channel, end, program, found[1], profile=profile)
                self._launch([rec], found[0], provider, entry)
        finally:
            with self._lock:
                self._starting.discard(starting)
                self._settled.notify_all()
        return rec, True

    def _join(self, wanted, owner, channel, end, program, profile):
        """start() of a program or on a stream that is being recorded, else None. Called with the lock held."""
        going = {}   # stream -> its recordings in progress
        for rec in self.store.all():
            if rec["state"] == "recording":
                going.setdefault((rec["provider"], rec["stream"]), []).append(rec)
        for stream in sorted(going, key=lambda stream: stream != wanted):   # its own stream first
            for rec in going[stream]:
                if (rec.get("channel") or {}).get("uid") != channel["uid"] or _show(rec.get("program")) != _show(program):
                    continue
                reader = self._reader_of(stream, going[stream])
                if reader is None:
                    break
                with reader.lock:
                    member = next((member for member in reader.members if member.id == rec["id"]), None)
                    if member:
                        changed = {"end": end} if end > rec["end"] else {}
                        told = rec.get("profiles") or [None]   # None: the owner's main profile, none being stored
                        if profile and profile not in told:
                            changed["profiles"] = told + [profile]
                        if changed:
                            rec = self.store.update(rec["id"], **changed)
                            member.end = rec["end"]
                        return rec, False
        reader = self._reader_of(wanted, going.get(wanted, ()))
        if reader is None:
            return None
        with reader.lock:
            rec = self._create(wanted, owner, channel, end, program, reader.copy, [dict(track) for track in reader.stored],
                               profile)
            reader.join(rec)
        return rec, True

    def _reader_of(self, stream, recs):
        """The reader of a stream with these recordings in progress, or None. Without one they are from before a restart
        and resume_all has not come to them yet: this goes on with them, and as there no claim is asked."""
        return self._running.get(stream) or self._launch([rec for rec in recs if rec["end"] > self.clock.time()])

    def _create(self, wanted, owner, channel, end, program, copy, tracks=(), profile=None):
        now = self.clock.time()   # one reading: the check and the start cannot disagree
        if end <= now:   # the reads before it can take longer than a short recording
            raise Refused(LATE)
        try:
            rec = self.store.create(owner, channel, *wanted, now, end, copy, program, tracks, profile)
        except OSError as error:
            log.warning("cannot create a recording of %s: %s", channel["name"], type(error).__name__)
            raise Refused(NO_FOLDER) from None
        log.info("recording %s (%s) started from stream %s%s", rec["id"], channel["name"], wanted[1],
                 PLAYS_ON[copy])
        return rec

    def active(self):
        """[(key, channel name, provider id, stream id)] of what is read from a source now (Hub.outside): one for each
        stream, however many recordings it feeds. Without the lock: start() and _finish() hold it while they wait for the
        disk. The starting ones are read first: one that goes on to run meanwhile is never missed."""
        names = {starting[1:]: "starting" for starting in list(self._starting)}
        names.update((stream, reader.name) for stream, reader in list(self._running.items()))
        return [(("recording", *stream), name, *stream) for stream, name in names.items()]

    def stop(self, rec_id, state="stopped"):
        """Ends a recording before its end, keeping what is saved. Nothing to do for one that is over or unknown. "done"
        is a user's stop: its end becomes now."""
        # One whose state cannot be written goes on, and can be stopped again.
        reader, rec = self._finish(rec_id, state, cut=state == "done")
        if reader and reader.thread:
            reader.thread.join(STOP_WAIT)
        return rec

    def resume_all(self):
        """After a restart: goes on with every recording whose end is ahead, and marks the others done."""
        try:
            found = self.store.all()
        except OSError as error:
            log.warning("cannot list the recordings: %s", type(error).__name__)
            return
        streams = {}
        for rec in found:
            if rec["state"] != "recording":
                continue
            if rec["end"] > self.clock.time():
                streams.setdefault((rec["provider"], rec["stream"]), []).append(rec)
                continue
            try:
                self._finish(rec["id"], "done")
            except (OSError, ValueError) as error:
                log.warning("cannot mark recording %s done: %s", rec["id"], type(error).__name__)
        for recs in streams.values():
            with self._lock:
                self._launch(recs)

    def close(self):
        """Stops every thread. The recordings stay in state recording, for resume_all."""
        with self._lock:
            self._closed = True
            readers = list(self._running.values())
            self._running.clear()
        for reader in readers:
            reader.stopped.set()
        until = time.monotonic() + STOP_WAIT
        for reader in readers:
            if reader.thread:
                reader.thread.join(max(0, until - time.monotonic()))

    def _launch(self, recs, *source):
        """The reader of these recordings of one stream, None when there are none or coax is closing. source is what
        start() found: address, provider, entry. Called with the lock held."""
        if self._closed or not recs:
            return None
        stream = (recs[0]["provider"], recs[0]["stream"])
        if stream not in self._running:
            self._running[stream] = _Reader(self, recs, *(source or (None, None, None)))
            self._spawn(self._running[stream])
        return self._running[stream]

    def _spawn(self, reader):
        reader.thread = threading.Thread(target=self._run, args=(reader,), name="recording", daemon=True)
        reader.thread.start()

    def _run(self, reader):
        wait = 0
        while wait is not None and not reader.stopped.wait(wait):
            wait = reader.poll_once()

    def _retire(self, reader):
        """Whether the reader has no recording left. No start can join it after that."""
        with self._lock:
            if reader.members:
                return False
            self._remove(reader)
            return True

    def _remove(self, reader):
        """Called with the lock held. A stream recorded again can have a new reader by now, which stays."""
        reader.stopped.set()
        stream = (reader.provider_id, reader.stream)
        if self._running.get(stream) is reader:
            del self._running[stream]

    def _finish(self, rec_id, state, reason="", end=None, cut=False):
        """The one way a recording ends: whoever comes second changes nothing. With an end only if that is still its end.
        cut moves an end that is still ahead to now. Returns the reader if retired, and a snapshot for Stop."""
        with self._lock:
            rec = self.store.get(rec_id)
            if rec is None or rec["state"] != "recording" or (end is not None and rec["end"] > end):
                return None, None
            reader = self._running.get((rec["provider"], rec["stream"]))
            with reader.lock if reader else nullcontext():   # no row comes between the length and the end
                rec = self.store.get(rec_id) or rec   # the reader can have added its tracks while this waited
                saved = {"end": min(rec["end"], self.clock.time())} if cut else {}
                try:
                    tracks = [track for track in rec["tracks"] if track["kind"] == "video"] or rec["tracks"]
                    saved["duration"] = max((sum(row["duration"] for row in self.store.rows(rec_id, track["id"]))
                                             for track in tracks), default=0)
                except (OSError, KeyError, TypeError) as error:   # it ends all the same
                    log.warning("cannot read the length of recording %s: %s", rec_id, type(error).__name__)
                try:
                    rec = self.store.update(rec_id, state=state, reason=reason, **saved)
                except KeyError:   # deleted meanwhile
                    return None, None
                if reader:
                    reader.leave(rec_id)
            if reader and not reader.members:
                self._remove(reader)
            else:
                reader = None
            # A plain stop precedes DELETE. Count the library only after the caller removes that folder.
            notify = False
            if state != "stopped" or reason:
                # A manual Stop needs no completion alert, but the owner should know if nothing was kept.
                queued = self._queue_locked(rec if self.ended else None, cut)
                notify = self.ended and not cut and not queued
        log.info("recording %s (%s) %s%s", rec_id, rec["channel"]["name"], state, reason and ": " + reason)
        if notify:
            self._notify(rec)
        return reader, rec
