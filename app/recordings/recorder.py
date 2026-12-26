"""Recording a protected channel: one thread per recording reads the source's playlists and saves the encrypted segments
exactly as sent. Nothing is decrypted.

Source addresses carry signed tokens: they stay in memory, and no log line has one or the text of an error that could.
"""
import hashlib
import logging
import re
import threading
import time
import traceback
from urllib.parse import urljoin

from app import drmrelay
from app.recordings import hls
from app.recordings.store import Full

log = logging.getLogger("coax.recordings")

POLL = 4.0                  # seconds between playlist reads
NEWEST = 3                  # segments a recording starts with
BATCH = 10                  # segments of one track per poll, so a long backlog cannot starve the other tracks
HOLD = 300                  # seconds a segment that does not come holds up its track before it is skipped
UNREADABLE_FOR = 300        # seconds a playlist cannot be read before the recording stops
BEHIND_FOR = 20             # seconds of a lower numbering before it is a new one, not an old playlist from a cache
IDLE = 60                   # seconds without a new segment before the addresses are asked for again
ASK_MOST = 60               # seconds between two such requests, at most
DEADLINE = 20               # seconds for one request
STOP_WAIT = 5               # seconds stop() and close() wait for threads
MAX_PLAYLIST = 16 << 20     # hours of segments with several key systems
MAX_SEGMENT = 64 << 20
REDIRECTS = 5
PRIVATE = -1                # the status of an address that is not on the public internet, which is never fetched

NO_COPY = "this channel has no copy that plays on every device yet"
NO_FOLDER = "the recordings folder is not available"
DUPLICATE = "you are already recording this channel"
UNREADABLE = "this channel's stream is in a form coax cannot record yet"
UNANSWERED = "this channel's stream did not answer, try again"
FULL = "the recordings disk is full"

_SEQUENCE = re.compile(r"^#EXT-X-MEDIA-SEQUENCE:\s*(\d+)", re.MULTILINE)


class Refused(Exception):
    """Why a recording cannot start, in words for the user."""


class _Unreadable(Exception):
    """A playlist in a form hls.segments refuses."""


def fetch_source(url, provider, binary):
    """(status, body, final address) of one GET, the body as text for a playlist. Status 0 is no whole answer.
    The caller has checked url; redirects are followed by hand to check each of them too."""
    import urllib3
    from app.providers import net
    end, nothing = time.monotonic() + DEADLINE, b"" if binary else ""
    resp = None
    try:
        resp = net.send("GET", url, provider, label="recording", deadline=end, follow=False, stream=True)
        for _ in range(REDIRECTS):
            if not resp.is_redirect:
                break
            url = urljoin(url, resp.headers["Location"])
            resp.close()
            if not drmrelay.public(url):
                return PRIVATE, nothing, url
            resp = net.send("GET", url, provider, label="recording", deadline=end, follow=False, stream=True)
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


def _load_state(provider_id):
    from app.providers import fastchannels
    return fastchannels.load_state(provider_id)


def _playlist(fetch, url, provider):
    """(text, base address), or None when the address did not answer with a playlist."""
    status, text, base = fetch(url, provider, False)
    return (text, base) if status == 200 and text.lstrip("\ufeff \r\n").startswith("#EXTM3U") else None


def shared_copy(provider, entry, fetch, relay):
    """The source playlist address when both key systems have a license address and every protected segment in the first
    video playlist has both on fMP4, else None. Refused or RelayError when the source does not answer, ValueError when
    it cannot be read."""
    found = drmrelay.addresses(provider, entry, hls.FAIRPLAY)
    if not (found and drmrelay.addresses(provider, entry, hls.WIDEVINE)):
        return None
    url = relay.manifest(provider, found)
    if isinstance(url, bytes):   # a manifest FastChannels serves itself is DASH: no copy to save
        return None
    master = _playlist(fetch, url, provider)
    if master is None:
        raise Refused(UNANSWERED)
    video = next((track for track in hls.tracks(*master) if track["kind"] == "video"), None)
    if video is None:
        return None
    media = _playlist(fetch, video["url"], provider)
    if media is None:
        raise Refused(UNANSWERED)
    groups = {(segment["keys"], bool(segment["map"])) for segment in hls.segments(*media)
              if hls.protected(segment["keys"])}
    return url if groups and all(hls.on_every_device(keys, fmp4) for keys, fmp4 in groups) else None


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
        self.url = None         # None until a master lists this track
        self.last = last        # the number of the last segment saved
        self.through = through  # about when that segment ended on the source
        self.offset = 0         # file number minus the source's, once the source has started over
        self.gap = False        # the next segment does not follow the last one
        self.init = ("", "")    # (address, file name) of the init segment last saved
        self.saved_at = now     # when a segment was last saved or left out
        self.held = (None, 0)   # (number, since when) of a segment that does not come
        self.behind = self.unreadable = None   # since when the numbering is lower, or the playlist cannot be read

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
        if self.last is not None and first <= self.last + 1 <= newest + 1:
            self.behind = None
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
        self.last, self.through = first + at - 1, ends[at] - segments[at]["duration"]
        return [(first + i, segments[i], ends[i]) for i in range(at, len(segments))]


class _Reader:
    """One recording. poll_once() is the whole of its work; the thread only waits between calls."""

    def __init__(self, recorders, rec, url, provider, entry):
        self.owner, self.store = recorders, recorders.store
        self.id, self.name = rec["id"], rec["channel"]["name"]
        self.provider_id, self.stream = rec["provider"], rec["stream"]
        self.end = rec["end"]
        self.url = url         # the source address start() got, used once: a second ask could be a second stream
        self.stopped = threading.Event()
        self.thread = None
        self.provider, self.entry = provider, entry   # None after a restart, until _ask looks them up
        self.tracks = None              # the _Tracks with a playlist, once read from the store
        self.systems, self.key_ids = set(rec["systems"]), set(rec["key_ids"])
        self.ask, self.ask_at, self.ask_wait = True, 0.0, POLL
        self.troubles, self.clean = set(), True
        self.told = False               # the warning about an address inside this network, once per recording
        self.left_out = False           # the warning about segments not every device can play, once per recording

    def _fetch(self, url, provider, binary):
        answer = self.owner.fetch(url, provider, binary)
        if answer[0] == PRIVATE and not self.told:
            self.told = True
            log.warning("recording %s (%s): the source named an address inside this network", self.id, self.name)
        return answer

    def _trouble(self, text):
        """Logged once until a poll without trouble."""
        self.clean = False
        if text not in self.troubles:
            self.troubles.add(text)
            log.warning("recording %s (%s): %s", self.id, self.name, text)

    def poll_once(self):
        """Seconds until the next poll, None when the recording is over."""
        try:
            return self._step()
        except Exception as error:  # noqa: BLE001 - nothing ends a recording but its end; tried again at the next poll
            if not (isinstance(error, KeyError) and error.args == (self.id,)):   # else deleted: get() says so next
                self._failed(error)
            return POLL

    def _failed(self, error):
        at = traceback.extract_tb(error.__traceback__)[-1]
        self._trouble("%s in %s, trying again" % (type(error).__name__, at.name))

    def _step(self):
        rec = self.store.get(self.id)
        if rec is None or rec["state"] != "recording":
            return None
        self.end = rec["end"]
        now = self.owner.clock.time()
        last, more = now >= self.end, False
        self.clean = True
        try:
            more = self._poll(rec)
        except Full:
            self.owner._finish(self.id, "stopped", FULL)
            return None
        except _Unreadable:
            self.owner._finish(self.id, "stopped", UNREADABLE)
            return None
        except Exception as error:  # noqa: BLE001 - a failing source must not keep an ended recording open
            if not last:
                raise
            self._failed(error)
        if self.stopped.is_set():
            return None
        if self.clean:
            self.troubles.clear()
        if more:
            return 0
        if last:
            self.owner._finish(self.id, "done")
            return None
        return min(POLL, max(0, self.end - self.owner.clock.time()))

    def _look_up(self):
        """The provider and the channel's entry as FastChannels has them now, or the last ones known."""
        provider = next((p for p in self.owner.config_get().get("providers") or [] if p.get("id") == self.provider_id),
                        None)
        if provider:
            self.provider = provider
            self.entry = _load_state(self.provider_id)["resolved"].get(self.stream) or self.entry

    def _poll(self, rec):
        """Reads every playlist, then saves what is new. Whether there is more to save right away."""
        if self.tracks is None:
            self.tracks = [self._track(rec, track["id"]) for track in rec["tracks"] if track.get("url") != ""]
        if self.ask:
            self._ask(rec)
        failed, new = not self.tracks, []
        for track in self.tracks:
            if self.stopped.is_set():
                return False
            media = _playlist(self._fetch, track.url, self.provider) if track.url else None
            if media is None:
                failed, track.unreadable, track.behind = True, None, None
                self._trouble("the playlist of %s did not answer, trying again" % track.id)
                continue
            try:
                segments = hls.segments(*media)
            except ValueError:
                now = self.owner.clock.time()
                if now - _since(track, "unreadable", now) >= UNREADABLE_FOR:
                    raise _Unreadable() from None
                failed = True
                self._trouble("the playlist of %s cannot be read, trying again" % track.id)
                continue
            track.unreadable = None
            new.append((track, track.new(media[0], segments, self.owner.clock.time())))
        more = [self._save_new(track, segments) for track, segments in new]
        now = self.owner.clock.time()
        self.ask = failed or any(now - track.saved_at >= IDLE for track in self.tracks)
        if not self.ask:
            self.ask_at, self.ask_wait = 0.0, POLL
        return any(more)

    def _track(self, rec, track_id):
        rows = self.store.rows(self.id, track_id)
        if not rows:
            return _Track(track_id, self.owner.clock.time())
        last = int(rows[-1]["file"].rpartition("-")[2].partition(".")[0])
        return _Track(track_id, self.owner.clock.time(), last,
                      rec["start"] + sum(row["duration"] for row in rows[NEWEST:]))

    def _ask(self, rec):
        """Asks FastChannels for the source's addresses, less and less often while that does not help."""
        now = self.owner.clock.time()
        if now < self.ask_at:
            return
        self.ask_at, self.ask_wait = now + self.ask_wait, min(2 * self.ask_wait, ASK_MOST)
        url, self.url = self.url, None
        if not url:
            self._look_up()
            found = self.entry and drmrelay.addresses(self.provider, self.entry, hls.FAIRPLAY)
            try:
                url = found and self.owner.relay.manifest(self.provider, found)
                url = None if isinstance(url, bytes) else url
            except drmrelay.RelayError as error:   # its text never has an address
                self._trouble(str(error))
                return
        master = _playlist(self._fetch, url, self.provider) if url else None
        listed = hls.tracks(*master) if master else []
        if not listed:
            self._trouble("the source gave no playlist, trying again")
            return
        stored = list(rec["tracks"])
        if all(track.last is None for track in self.tracks):
            known = {track["id"] for track in stored}
            for track in listed:
                if track["id"] not in known:
                    kept = {key: track[key] for key in ("id", "kind", "line")}
                    if not track["url"]:
                        kept["url"] = ""
                    self.store.add_track(self.id, kept)
                    stored.append(kept)
                    if track["url"]:
                        self.tracks.append(_Track(track["id"], now))
        self._address(stored, listed)

    def _address(self, stored, listed):
        """Gives each track its playlist: the one with its own line first, the master may list them in a new order."""
        left = [track for track in listed if track["url"]]
        lines = {track["id"]: track["line"] for track in stored}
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
        """Saves the next few segments in order. Whether there are more to save right away."""
        for number, segment, ended in new[:BATCH]:
            if track.through >= self.end:
                return False
            if not hls.on_every_device(segment["keys"], bool(segment["map"])):
                if not self.left_out:
                    self.left_out = True
                    log.warning("recording %s (%s): segments that not every device can play are left out",
                                self.id, self.name)
                track.last, track.through, track.gap = number, ended, True
                track.saved_at = self.owner.clock.time()   # the source is not idle, new addresses would not help
                continue
            if self._save(track, number, segment, ended):
                continue
            if self.stopped.is_set():
                return False
            now = self.owner.clock.time()
            if track.held[0] != number:
                track.held = (number, now)
            if now < self.end:
                if now - track.held[1] < HOLD:
                    return False
            elif now - max(self.end, track.saved_at) >= HOLD:   # nothing comes any more: the recording has to end
                return False
            track.last, track.through, track.gap = number, ended, True
        return len(new) > BATCH and track.through < self.end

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

    def _save(self, track, number, segment, end):
        """Whether the segment is now on disk with its row."""
        if segment["map"] and segment["map"] != track.init[0]:
            body = self._get(track, segment["map"])
            if body is None:
                return False
            name = "%s-init-%s.mp4" % (track.id, hashlib.sha1(body).hexdigest()[:8])
            self.store.write(self.id, name, body)
            self._learn(set(), set(hls.key_ids(body)))
            track.init = (segment["map"], name)
        body = self._get(track, segment["url"])
        if body is None:
            return False
        name = "%s-%d.mp4" % (track.id, number)
        self.store.write(self.id, name, body)
        self._learn(hls.systems(segment["keys"], bool(segment["map"])), set())
        self.store.append(self.id, track.id, {
            "file": name, "duration": segment["duration"], "keys": list(segment["keys"]),
            "map": track.init[1] if segment["map"] else "",
            "discontinuity": segment["discontinuity"] or track.gap or number != track.last + 1})
        track.last, track.through, track.gap = number, end, False
        track.saved_at = self.owner.clock.time()
        return True

    def _learn(self, systems, key_ids):
        systems, key_ids = self.systems | systems, self.key_ids | key_ids
        if (systems, key_ids) != (self.systems, self.key_ids):
            self.store.update(self.id, systems=sorted(systems), key_ids=sorted(key_ids))
            self.systems, self.key_ids = systems, key_ids


class Recorders:
    """The recordings in progress. One Store and one Relay, shared by every thread."""

    def __init__(self, store, relay, config_get, fetch=None, clock=time):
        self.store, self.relay, self.config_get = store, relay, config_get
        self._fetch, self.clock = fetch or fetch_source, clock
        self._lock = threading.Lock()
        self._running = {}       # recording id -> _Reader
        self._starting = set()   # (owner, provider id, stream id) being looked at by start()
        self._closed = False

    def fetch(self, url, provider, binary):
        """Every read of the source: a playlist must not make coax read its own network and serve that to a user."""
        if not drmrelay.public(url):
            return PRIVATE, b"" if binary else "", url
        return self._fetch(url, provider, binary)

    def start(self, owner, channel, provider, entry, stream_id, end):
        """The new recording, or Refused."""
        wanted = (owner, provider["id"], str(stream_id))
        if not self.store.usable():
            raise Refused(NO_FOLDER)
        if self.store.full():
            raise Refused(FULL)
        with self._lock:
            if wanted in self._starting or any(
                    rec["state"] == "recording" and (rec["owner"], rec["provider"], rec["stream"]) == wanted
                    for rec in self.store.all()):
                raise Refused(DUPLICATE)
            self._starting.add(wanted)
        try:
            try:
                copy = shared_copy(provider, entry, self.fetch, self.relay)
            except drmrelay.RelayError as error:
                log.warning("cannot record %s: %s", channel["name"], error)   # its text never has an address
                raise Refused(UNANSWERED) from None
            except ValueError:
                raise Refused(UNREADABLE) from None
            if copy is None:
                raise Refused(NO_COPY)
            try:
                rec = self.store.create(owner, channel, provider["id"], str(stream_id), self.clock.time(), end,
                                        "shared")
            except OSError as error:
                log.warning("cannot create a recording of %s: %s", channel["name"], type(error).__name__)
                raise Refused(NO_FOLDER) from None
            self._launch(rec, copy, provider, entry)
        finally:
            with self._lock:
                self._starting.discard(wanted)
        log.info("recording %s (%s) started", rec["id"], channel["name"])
        return rec

    def stop(self, rec_id):
        """Ends a recording before its end, keeping what is saved. Nothing to do for one that is over or unknown."""
        # The state goes first: if it cannot be written the thread goes on, and stop() can be called again.
        self._finish(rec_id, "stopped")
        with self._lock:
            reader = self._running.pop(rec_id, None)
        if reader:
            reader.stopped.set()
            if reader.thread:
                reader.thread.join(STOP_WAIT)

    def resume_all(self):
        """After a restart: goes on with every recording whose end is ahead, and marks the others done."""
        try:
            found = self.store.all()
        except OSError as error:
            log.warning("cannot list the recordings: %s", type(error).__name__)
            return
        for rec in found:
            if rec["state"] != "recording":
                continue
            if rec["end"] > self.clock.time():
                self._launch(rec)
                continue
            try:
                self._finish(rec["id"], "done")
            except (OSError, ValueError) as error:
                log.warning("cannot mark recording %s done: %s", rec["id"], type(error).__name__)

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

    def _launch(self, rec, url=None, provider=None, entry=None):
        with self._lock:
            if self._closed or rec["id"] in self._running:
                return
            reader = self._running[rec["id"]] = _Reader(self, rec, url, provider, entry)
            self._spawn(reader)

    def _spawn(self, reader):
        reader.thread = threading.Thread(target=self._run, args=(reader,), name="recording", daemon=True)
        reader.thread.start()

    def _run(self, reader):
        wait = 0
        while wait is not None and not reader.stopped.wait(wait):
            wait = reader.poll_once()
        with self._lock:
            self._running.pop(reader.id, None)

    def _finish(self, rec_id, state, reason=""):
        """The one way a recording ends: whoever comes second changes nothing."""
        with self._lock:
            rec = self.store.get(rec_id)
            if rec is None or rec["state"] != "recording":
                return
            try:
                self.store.update(rec_id, state=state, reason=reason)
            except KeyError:   # deleted meanwhile
                return
        log.info("recording %s (%s) %s%s", rec_id, rec["channel"]["name"], state, reason and ": " + reason)
