"""Who may see Coax's libraries: each client token is checked by the identity sidecar itself.

A Plex app sends its token (X-Plex-Token header or query). coax asks the sidecar for /library/sections with that
token, as WonkVOD does: the sidecar answers 401 to a stranger, and to a user it shared libraries with it lists only
those. The movies control library visible ("Coax Movies", by title) grants every movie library coax serves, the TV
one ("Coax TV Shows") every TV library, so sharing in Plex works the usual way. Answers are cached by the token's SHA-256 (never the token): 2 minutes for a valid one, 30 seconds
for a refused one, so a revoked share ends quickly and a request burst asks the sidecar once.

The sidecar must refuse a stranger. It is started with ALLOWED_NETWORKS (the private ranges) so coax can claim it
on Connect, but Plex lets anyone on an allowed network in with any token, or none. So Connect clears the setting,
and before trusting the sidecar's answers coax checks (every CANARY_EVERY seconds) that it refuses a made-up
token. If it does not, coax clears the setting itself; if it still lets the made-up token in, every client is
refused (503) until it does: coax fails closed. Requests passed through to the sidecar wait on the same check.

Tokens are never logged.
"""

import collections
import hashlib
import logging
import secrets
import threading
import time
import xml.etree.ElementTree as ET

import requests

log = logging.getLogger("coax.plex")

VALID_TTL = 120.0
INVALID_TTL = 30.0
CACHE_LIMIT = 4096
TIMEOUT = 3.0
CANARY_EVERY = 60.0
CANARY_RETRY = 5.0      # an unanswered check is tried again this soon: a sidecar back after a second must not
                        # refuse every uncached viewer for the rest of a minute

Grant = collections.namedtuple("Grant", "valid movies tv")
DENIED = Grant(False, False, False)


class Unavailable(Exception):
    """The sidecar could not answer: the client gets 503, never a 401 that would make it sign out."""


class SidecarDown(Unavailable):
    """The sidecar could not be REACHED (or was unreachable moments ago): distinct from failing closed
    because it lets strangers in. authorize() may serve a still-valid cached grant through a brief outage;
    it never serves one past a fail-closed canary."""


def token_of(headers, query):
    return ((headers.get("X-Plex-Token") or "").strip() or (query.get("X-Plex-Token") or "").strip())


def token_hash(token):
    return hashlib.sha256(token.encode("utf-8")).digest()


class Authorizer:
    def __init__(self, get_url, session=None, clock=time.monotonic):
        self.get_url = get_url              # the sidecar's address (config plex.identity_url), read each time
        self.clock = clock
        self.http = session or requests.Session()
        self.http.trust_env = False         # straight to the sidecar on the LAN, never through a proxy
        self._lock = threading.Lock()
        self._cache = collections.OrderedDict()   # sha256 -> (Grant, expires)
        self._flights = {}                        # sha256 -> [Event, Grant | None, error | None]
        self._canary_at = None                    # when the sidecar last refused a made-up token
        self._canary_try = None                   # when the canary last could not REACH the sidecar (outage backoff)
        self._canary_lock = threading.Lock()

    def authorize(self, token):
        """Grant for a token. Raises Unavailable when the sidecar cannot be asked."""
        if not isinstance(token, str) or not token or not all(33 <= ord(ch) <= 126 for ch in token):
            return DENIED   # an exotic token (non-Latin-1/control) can never be a Plex token, and would crash header prep
        # The canary gate comes before the cache: a sidecar recreated with its allowed networks set must not
        # serve cached grants until the next uncached check notices. The check is throttled to once a minute
        # internally, so asking here costs a clock read on the common path. (Dec 2026 review) Through a brief
        # sidecar OUTAGE (SidecarDown: unreachable, not fail-closed) a still-valid cached grant is served
        # instead of locking every viewer out for a minute (RevEngine review).
        key = token_hash(token)
        try:
            self._check_canary()
        except SidecarDown:
            with self._lock:
                hit = self._cache.get(key)
                if hit is not None and self.clock() < hit[1]:
                    self._cache.move_to_end(key)
                    return hit[0]
            raise
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and self.clock() < hit[1]:
                self._cache.move_to_end(key)
                return hit[0]
            self._cache.pop(key, None)
            flight = self._flights.get(key)
            leader = flight is None
            if leader:
                flight = self._flights[key] = [threading.Event(), None, None]
        if not leader:   # the same token is being checked right now: wait for that answer
            if not flight[0].wait(TIMEOUT + 1):
                raise Unavailable("the Plex sidecar did not answer")
            if flight[2] is not None:
                raise flight[2]
            return flight[1]
        grant = error = None
        try:
            self._check_canary()
            grant = self._ask(token)
        except Unavailable as exc:
            error = exc
        except Exception as exc:  # noqa: BLE001 - never leak the flight: cleanup below must always run
            error = Unavailable("the Plex sidecar did not answer (%s)" % exc.__class__.__name__)
        with self._lock:
            del self._flights[key]
            flight[1], flight[2] = grant, error
            if grant is not None:
                self._cache[key] = (grant, self.clock() + (VALID_TTL if grant.valid else INVALID_TTL))
                while len(self._cache) > CACHE_LIMIT:
                    self._cache.popitem(last=False)
        flight[0].set()
        if error is not None:
            raise error
        return grant

    def _ask(self, token):
        base = (self.get_url() or "").strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise Unavailable("the Plex sidecar address is not set")
        headers = {"Accept": "application/xml", "X-Plex-Token": token,
                   "X-Plex-Client-Identifier": "coax-authorization", "X-Plex-Product": "coax"}
        try:
            resp = self.http.get(base + "/library/sections", headers=headers, timeout=TIMEOUT,
                                 allow_redirects=False, stream=True)
        except requests.RequestException as exc:
            raise Unavailable("the Plex sidecar did not answer (%s)" % exc.__class__.__name__) from None
        try:
            if resp.status_code == 401:
                return DENIED
            if resp.status_code != 200:
                raise Unavailable("the Plex sidecar answered %d" % resp.status_code)
            body = resp.raw.read(1024 * 1024, decode_content=True)
        except (requests.RequestException, OSError) as exc:
            raise Unavailable("the Plex sidecar answer broke off (%s)" % exc.__class__.__name__) from None
        finally:
            resp.close()
        try:
            root = ET.fromstring(body)
        except ET.ParseError:
            raise Unavailable("the Plex sidecar answered something that is not a section list") from None
        if root.tag != "MediaContainer":
            raise Unavailable("the Plex sidecar answered something that is not a section list")
        return grant_of(root.iter("Directory"))

    def check_closed(self):
        """Raises Unavailable unless the sidecar refuses strangers: for requests forwarded to it with no token check."""
        self._check_canary()

    def _check_canary(self):
        """Make sure the sidecar refuses a made-up token; else clear its allowed networks, else fail closed.
        An unreachable sidecar is remembered for CANARY_RETRY (RevEngine review): without the backoff, every
        request re-asked serially behind this lock for a full TIMEOUT. Only a failed ASK stamps it: the
        lets-anyone-in path below asked successfully, so the next request may ask again (and succeed once the
        networks are cleared)."""
        with self._canary_lock:
            now = self.clock()
            if self._canary_at is not None and now - self._canary_at < CANARY_EVERY:
                return
            if self._canary_try is not None and now - self._canary_try < CANARY_RETRY:
                raise SidecarDown("the Plex sidecar did not answer")   # unreachable moments ago: fail fast
            try:
                lets_in = self._ask("coax-canary-" + secrets.token_hex(16)).valid
            except Unavailable:
                self._canary_try = self.clock()
                raise SidecarDown("the Plex sidecar did not answer") from None
            if lets_in:
                log.warning("Plex: the sidecar lets any token in (its allowed networks); clearing them")
                self.close_networks()
                if self._ask("coax-canary-" + secrets.token_hex(16)).valid:
                    raise Unavailable("the Plex sidecar lets any token in: clear allowedNetworks in its settings")
            self._canary_at = self.clock()

    def close_networks(self, token=None):
        """Clear the sidecar's allowed networks (Plex's "allowed without auth" list). With no token this only works
        while the setting is still open, which is when it is needed."""
        base = (self.get_url() or "").strip().rstrip("/")
        headers = {"X-Plex-Client-Identifier": "coax-authorization", "X-Plex-Product": "coax"}
        if token:
            headers["X-Plex-Token"] = token
        try:
            resp = self.http.put(base + "/:/prefs", params={"allowedNetworks": ""}, headers=headers, timeout=TIMEOUT,
                                 allow_redirects=False)
            resp.close()
            return resp.status_code == 200
        except requests.RequestException:
            return False

    def forget(self):
        with self._lock:
            self._cache.clear()
        # The sidecar changed (Connect/Disconnect, a new identity): the next authorize asks the canary again
        # instead of trusting the stamp from the previous sidecar.
        with self._canary_lock:
            self._canary_at = None
            self._canary_try = None


def grant_of(directories):
    """The grant a sidecar section list gives: the movies control library (titled "Coax Movies") grants every
    movie library, the TV one every TV library. By title only, never by positional section id: if the sidecar
    already had a personal library at section 1 before Connect created the control libraries, a viewer shared
    only that library would otherwise be granted every Coax movie. Renaming a control library therefore
    under-grants (fails closed) until the name is put back. (Dec 2026 review)"""
    movies = tv = False
    for d in directories:
        title = (d.get("title") or "").strip()
        movies = movies or title == "Coax Movies"
        tv = tv or title == "Coax TV Shows"
    return Grant(True, movies, tv)
