"""Plex's own details for coax's titles: posters, summaries, ratings, cast, from Plex's metadata service.

A provider's catalog has a name, a year, maybe a plot and a small poster. Plex apps look bare with only that, so a
background worker matches every movie and show that is in coax's Plex libraries on metadata.provider.plex.tv (by
TMDB id when the provider gives one, else by title and year) and keeps what the library answers need in
<data>/cache/plex-metadata.json. It signs in with the identity sidecar's own online token (its Preferences.xml), so
it needs nothing from the user and only runs once the sidecar is claimed.

- Entries are keyed by what was asked (kind plus TMDB id, or kind plus title and year), so the same title from two
  providers is asked for once.
- A title with no match is remembered and asked for again after 7 days; a matched one is kept.
- What a Plex app opens (a title's details, the page of a library it shows) jumps the queue.
- At most 4 requests at once, a short pause between batches, and a growing pause after 429 or a server error, so a
  92,000-title catalog trickles in without hammering Plex.
- The file is written whole and swapped in (atomic), at most every few seconds, and read back at start.

Episodes keep the provider's data; their show carries Plex's poster and art.
"""

import concurrent.futures
import json
import logging
import math
import os
import re
import threading
import time
from collections import deque

import requests

log = logging.getLogger("coax.plex")

SERVICE = "https://metadata.provider.plex.tv"
WORKERS = 4
PAUSE = 1.0                   # seconds between batches
RETRY_NONE = 7 * 86400        # a title with no match is asked for again after a week
RETRY_ERROR = 3600            # one that failed for another reason, after an hour
BACKOFF_FIRST, BACKOFF_MAX = 30.0, 900.0
SAVE_EVERY = 60.0   # the whole store is rewritten: often enough to lose little, rarely enough to stay cheap
IDLE_WAIT = 600.0             # an idle worker looks for due retries this often
TIMEOUT = 15
ROLES_KEPT, DIRECTORS_KEPT, GENRES_KEPT, GUIDS_KEPT = 10, 5, 8, 10
SCALARS = ("summary", "tagline", "studio", "contentRating", "rating", "ratingImage", "audienceRating",
           "audienceRatingImage", "originallyAvailableAt", "year", "duration")
_STR_SCALARS = ("summary", "tagline", "studio", "contentRating", "ratingImage", "audienceRatingImage",
                "originallyAvailableAt")
_NUM_SCALARS = ("rating", "audienceRating", "year", "duration")


def _clean_scalars(d):
    """SCALARS of a dict, per-field typed: string fields str-only, numeric fields finite
    non-bool numbers (range compared before any float conversion, so a huge int from
    JSON cannot OverflowError). Shared by extract() and the store cleaner."""
    out = {}
    for k in _STR_SCALARS:
        if isinstance(d.get(k), str) and d.get(k).strip() != "":
            out[k] = d[k].strip()
    for k in _NUM_SCALARS:
        v = d.get(k)
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        if v == v and abs(v) < 10 ** 15:
            out[k] = v
    for k in ("ratingImage", "audienceRatingImage"):
        # Rating images are https URLs or the known service scheme (rottentomatoes://…):
        # no other schemes, no whitespace/control/surrogate characters.
        if k in out and not (re.fullmatch(r"(?:https|rottentomatoes)://\S+", out[k], re.IGNORECASE)
                             and not any(ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF
                                         for c in out[k])):
            del out[k]
    return out
_SPACE = re.compile(r"\s+")


class Busy(Exception):
    """Plex's service asked us to slow down (429) or failed (5xx)."""


def _canon_tmdb(value):
    """Canonical TMDB id string (ASCII digits, leading zeros stripped, non-zero, bounded
    length) or "". No int(): an unbounded digit string must not raise."""
    s = str(value or "").strip()
    if not re.fullmatch(r"[0-9]+", s):
        return ""
    s = s.lstrip("0")
    return s if 0 < len(s) <= 19 else ""


def key_for(kind, title, year=0, tmdb=""):
    """The cache key of a title: 'movie|tmdb:949', or 'show|t:breaking bad|2008' without a TMDB id."""
    canon = _canon_tmdb(tmdb)
    if canon:
        return "%s|tmdb:%s" % (kind, canon)
    return "%s|t:%s|%s" % (kind, _SPACE.sub(" ", (title or "").strip().lower()), int(year or 0) or "")


def _https(url):
    url = (url or "").strip() if isinstance(url, str) else ""
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in url):
        return ""
    return url if url.lower().startswith("https://") else ""


def extract(item):
    """What the library merges, from one Metadata entry of Plex's service: small and flat."""
    if not isinstance(item, dict):
        return {}

    def _dicts(key):
        values = item.get(key)
        return [v for v in values if isinstance(v, dict)] if isinstance(values, list) else []

    out = _clean_scalars(item)
    images = {i.get("type"): _https(i.get("url")) for i in _dicts("Image") if isinstance(i.get("type"), str)}
    thumb = _https(item.get("thumb")) or images.get("coverPoster") or ""
    art = _https(item.get("art")) or images.get("background") or ""
    if thumb:
        out["thumb"] = thumb
    if art:
        out["art"] = art
    genres, _seen = [], set()
    for g in _dicts("Genre"):
        if isinstance(g.get("tag"), str) and g.get("tag").strip() \
                and g.get("tag").strip().lower() not in _seen:
            _seen.add(g.get("tag").strip().lower())
            genres.append(g.get("tag").strip())
    if genres:
        out["Genre"] = list(dict.fromkeys(genres))[:GENRES_KEPT]
    roles = []
    for r in _dicts("Role"):
        if isinstance(r.get("tag"), str) and r.get("tag").strip():
            entry = {"tag": r["tag"].strip()}
            if isinstance(r.get("role"), str) and r.get("role").strip():
                entry["role"] = r["role"].strip()
            if _https(r.get("thumb")):
                entry["thumb"] = _https(r.get("thumb"))   # stored stripped, as checked
            roles.append(entry)
        if len(roles) >= ROLES_KEPT:
            break
    if roles:
        out["Role"] = roles
    directors = [{"tag": d["tag"].strip(), **({"thumb": _https(d.get("thumb"))} if _https(d.get("thumb")) else {})}
                 for d in _dicts("Director") if isinstance(d.get("tag"), str) and d.get("tag").strip()]
    if directors:
        out["Director"] = directors[:DIRECTORS_KEPT]
    guids = []
    for g in _dicts("Guid"):
        raw = g.get("id")
        if not isinstance(raw, str):
            continue
        raw = raw.strip()
        if raw.startswith("tmdb://"):
            canon = _canon_tmdb(raw[len("tmdb://"):])
            if canon:
                guids.append("tmdb://" + canon)
        elif re.match(r"^(imdb|tvdb)://\w+$", raw):
            guids.append(raw)
    guids = list(dict.fromkeys(guids))[:GUIDS_KEPT]   # canonicalization can collapse spellings: dedupe, then cap
    if guids:
        out["Guid"] = guids
    if str(item.get("guid") or "").strip().startswith("plex://"):
        out["plex_guid"] = str(item.get("guid")).strip()
    return out


def best(found, kind, year):
    """The match to keep: the right kind, the year when the provider gave one (a year either side for release
    dates that differ by country), else the service's first answer."""
    items = [m for m in found if isinstance(m, dict) and m.get("type") == kind] \
        if isinstance(found, list) else []
    if not items:
        return None
    want = _safe_year(year)
    if want:
        for m in items:
            got = _safe_year(m.get("year"))
            if got is not None and abs(got - want) <= 1:
                return m
        return None   # a remake or another title of the same name: no answer beats a wrong poster
    return items[0]


def _safe_year(value):
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _clean_entry(value):
    """One stored item, normalized: numeric finite `at`, `m` a dict of validated shapes or
    None. Anything else would crash get()/_due()/the library merge on every restart."""
    if not isinstance(value, dict):
        return None
    at = value.get("at")
    out = dict(value)
    # Range before isfinite: math.isfinite(10**400) raises OverflowError itself.
    out["at"] = at if isinstance(at, (int, float)) and not isinstance(at, bool) \
        and 0 <= at <= 4102444800 and math.isfinite(at) else 0
    m = value.get("m")
    if not isinstance(m, dict):
        out["m"] = None
        return out
    m = dict(m)
    # Whitelist to extract()'s keys only: an unknown key (hand-edited file, older build)
    # must not make a fieldless entry count as matched forever.
    _allowed = set(SCALARS) | {"thumb", "art", "Genre", "Guid", "Director", "Role", "plex_guid"}
    m = {k: v for k, v in m.items() if k in _allowed}
    # Per-field whitelist matching extract()'s shapes (a wrong shape stored by an older
    # build, or a hand-edited file, must not crash the library merge or lose fields):
    for key in ("Genre", "Guid"):   # list[str] in extract's shape
        vals = m.get(key)
        if isinstance(vals, list):
            if key == "Genre":
                _out, _seen = [], set()
                for g in vals:
                    if isinstance(g, str) and g.strip() and g.strip().lower() not in _seen:
                        _seen.add(g.strip().lower())
                        _out.append(g.strip())
                m[key] = _out[:GENRES_KEPT]
            else:
                cleaned = []
                for g in vals:
                    if not isinstance(g, str):
                        continue
                    g = g.strip()
                    if g.startswith("tmdb://"):
                        canon = _canon_tmdb(g[len("tmdb://"):])
                        if canon:
                            cleaned.append("tmdb://" + canon)
                    elif re.match(r"^(imdb|tvdb)://\w+$", g):
                        cleaned.append(g)
                m[key] = list(dict.fromkeys(cleaned))[:GUIDS_KEPT]
        elif key in m:
            m[key] = []
    for key in ("Director", "Role"):   # rebuilt to extract's entry shape: str tag required
        vals = m.get(key)
        rebuilt = []
        if isinstance(vals, list):
            for g in vals:
                if not isinstance(g, dict) or not isinstance(g.get("tag"), str) or not g.get("tag").strip():
                    continue
                entry = {"tag": g["tag"].strip()}
                if isinstance(g.get("role"), str) and g.get("role").strip():
                    entry["role"] = g["role"].strip()
                if _https(g.get("thumb") if isinstance(g.get("thumb"), str) else ""):
                    entry["thumb"] = _https(g.get("thumb"))   # stored stripped, as checked
                rebuilt.append(entry)
        if rebuilt or key in m:
            m[key] = rebuilt[:(ROLES_KEPT if key == "Role" else DIRECTORS_KEPT)]
    for key in ("thumb", "art"):   # extract guarantees a non-empty https:// here (_https)
        if key in m:
            if isinstance(m[key], str):
                m[key] = m[key].strip()   # strip-then-check, store the stripped value (as plex_guid)
            if not (isinstance(m[key], str) and m[key] and _https(m[key]) == m[key]):
                del m[key]
    if "plex_guid" in m:
        if isinstance(m["plex_guid"], str):
            m["plex_guid"] = m["plex_guid"].strip()
        if not (isinstance(m["plex_guid"], str) and m["plex_guid"].startswith("plex://")):
            del m["plex_guid"]
    _scalars = _clean_scalars(m)
    m.update(_scalars)   # store the stripped/typed values, not the raw ones
    for key in SCALARS:
        if key in m and key not in _scalars:
            del m[key]
    for key in ("Genre", "Guid", "Director", "Role"):
        if m.get(key) == []:
            del m[key]   # an empty list is no field at all (but a legit 0.0 rating counts)
    # A fully-empty m (nothing survived cleaning) is no match stored: None keeps the
    # entry due for retry instead of counting it matched forever.
    out["m"] = m if m else None
    return out


class MetadataSync:
    def __init__(self, path, get_token, session=None, service=SERVICE, client_id="coax-metadata", pause=PAUSE,
                 clock=time.time):
        self.path = path
        self.get_token = get_token       # the sidecar's online token, or "" while it is not claimed
        self.http = session or requests.Session()
        self.http.trust_env = False
        self.service = service.rstrip("/")
        self.client_id = client_id
        self.pause = pause
        self.clock = clock
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._items = self._load()        # key -> {"at": ts, "m": fields | None, "err": bool}
        self._catalog = {}                # key -> {"kind", "title", "year", "tmdb"}
        self._todo = deque()
        self._front = deque()
        self._in_front = set()
        self._dirty = False
        self._saved = 0.0
        self._backoff = 0.0
        self._thread = None
        self.running = False

    # -- the store

    def _load(self):
        try:
            with open(self.path) as handle:
                data = json.load(handle)
            items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(items, dict):
                return {}
            # Normalize every entry: a corrupt store file must degrade, never kill
            # get()/_due()/_requeue() (and the worker thread) on every restart.
            return {k: v for k, v in ((k, _clean_entry(v)) for k, v in items.items()) if v is not None}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            log.warning("Plex details: %s not read (%s); starting over", self.path, exc)
            return {}

    def save(self, force=False):
        with self._lock:
            if not self._dirty or (not force and self.clock() - self._saved < SAVE_EVERY):
                return
            items = dict(self._items)   # a shallow copy: entries are replaced, never changed in place
            self._dirty, self._saved = False, self.clock()
        # Serialized outside the lock, so a title opened in an app or the Settings page never waits on it.
        body = json.dumps({"version": 1, "items": items}, separators=(",", ":"))
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as handle:
            handle.write(body)
        os.replace(tmp, self.path)

    def get(self, key):
        """The stored fields for a title key, or None (not matched, or not asked yet)."""
        hit = self._items.get(key)
        return hit.get("m") if hit else None

    def stored_at(self, key):
        """When the fields for a title key were stored (0 when none are): a title's updatedAt moves with it."""
        hit = self._items.get(key)
        return (hit.get("at") or 0) if hit and hit.get("m") else 0

    def _due(self, key, now):
        hit = self._items.get(key)
        if hit is None:
            return True
        if hit.get("m"):
            return False
        return now - (hit.get("at") or 0) > (RETRY_ERROR if hit.get("err") else RETRY_NONE)

    # -- what to ask for

    def set_catalog(self, catalog, prune=True):
        """Every title the library holds: {key: {"kind", "title", "year", "tmdb"}}. Rebuilds the queue.
        prune=False when a provider's catalog could not be read: its titles are missing, not gone."""
        with self._lock:
            self._catalog = dict(catalog)
            kept = {k: v for k, v in self._items.items() if k in self._catalog}   # titles gone for good leave the cache too
            if prune and len(kept) != len(self._items):
                self._items = kept
                self._dirty = True
        self._requeue()
        self._wake.set()

    def _requeue(self):
        now = self.clock()
        with self._lock:
            self._todo = deque(k for k in self._catalog if self._due(k, now))

    def want(self, keys):
        """Titles a Plex app is looking at: asked for before the rest."""
        now, added = self.clock(), False
        with self._lock:
            for key in keys:
                if key in self._catalog and key not in self._in_front and self._due(key, now):
                    self._front.append(key)
                    self._in_front.add(key)
                    added = True
        if added:
            self._wake.set()

    def _next(self, count):
        now, out = self.clock(), []
        with self._lock:
            for queue in (self._front, self._todo):
                while queue and len(out) < count:
                    key = queue.popleft()
                    self._in_front.discard(key)
                    if key in self._catalog and key not in out and self._due(key, now):
                        out.append(key)
            return [(k, dict(self._catalog[k])) for k in out]

    def status(self):
        with self._lock:
            total = len(self._catalog)
            done = sum(1 for k in self._catalog if k in self._items)
            matched = sum(1 for k in self._catalog if (self._items.get(k) or {}).get("m"))
        return {"total": total, "done": done, "matched": matched, "running": self.running}

    # -- asking Plex

    def _get(self, path, params, token):
        headers = {"Accept": "application/json", "X-Plex-Token": token, "X-Plex-Product": "coax",
                   "X-Plex-Client-Identifier": self.client_id}
        resp = self.http.get(self.service + path, params=params, headers=headers, timeout=TIMEOUT)
        try:
            if resp.status_code in (401, 429) or resp.status_code >= 500:
                # 401: the sidecar's token is not accepted (yet); no title is marked, the worker only waits
                raise Busy("Plex's metadata service answered %d" % resp.status_code)
            if resp.status_code == 404:
                return {}
            if resp.status_code != 200:
                raise requests.RequestException("Plex's metadata service answered %d" % resp.status_code)
            try:
                data = resp.json()
            except ValueError:
                return {}
            container = data.get("MediaContainer") if isinstance(data, dict) else None
            return container if isinstance(container, dict) else {}
        finally:
            resp.close()

    def lookup(self, query, token):
        """Plex's fields for one title, {} when there is no match. Raises Busy or RequestException."""
        kind = query.get("kind") or "movie"
        number = 1 if kind == "movie" else 2
        year = _safe_year(query.get("year")) or 0
        found = []
        _canon = _canon_tmdb(query.get("tmdb"))
        if _canon:
            found = self._get("/library/metadata/matches", {"type": number, "guid": "tmdb://%s" % _canon},
                              token).get("Metadata") or []
            year = 0   # an id match is the title, whatever year the provider wrote
        if not found and query.get("title"):
            params = {"type": number, "title": query["title"]}
            if year:
                params["year"] = year
            found = self._get("/library/metadata/matches", params, token).get("Metadata") or []
        match = best(found, kind, year)
        if match is None:
            return {}
        if not (match.get("Genre") or match.get("Role")) and match.get("ratingKey"):
            # the matches answer usually carries everything already; when it is short, ask for the full entry
            detail = self._get("/library/metadata/%s" % match["ratingKey"], None, token).get("Metadata") or []
            if isinstance(detail, list) and detail and isinstance(detail[0], dict):
                match = dict(match, **detail[0])
        return extract(match)

    def run_batch(self, token):
        """Ask for the next few titles at once. Returns how many were asked; raises Busy to slow down."""
        batch = self._next(WORKERS)
        if not batch:
            return 0
        busy = None
        with concurrent.futures.ThreadPoolExecutor(max_workers=WORKERS) as pool:
            futures = {pool.submit(self.lookup, query, token): key for key, query in batch}
            for future in concurrent.futures.as_completed(futures):
                key = futures[future]
                try:
                    fields, err = future.result(), False
                except Busy as exc:
                    busy = exc
                    with self._lock:
                        self._front.appendleft(key)   # asked again first, after the pause
                        self._in_front.add(key)
                    continue
                except (requests.RequestException, ValueError) as exc:
                    log.debug("Plex details: %s not read: %s", key, exc.__class__.__name__)
                    fields, err = None, True
                except Exception as exc:  # noqa: BLE001 - an odd answer for one title never loses the others
                    log.debug("Plex details: %s not read: %s", key, exc.__class__.__name__)
                    fields, err = None, True
                with self._lock:
                    self._items[key] = {"at": int(self.clock()), "m": fields or None, **({"err": True} if err else {})}
                    self._dirty = True
        self.save()
        if busy is not None:
            raise busy
        return len(batch)

    # -- the worker

    def start(self):
        if self._thread is None:
            self._thread = threading.Thread(target=self._run, name="plex-metadata", daemon=True)
            self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._wake.set()

    def _run(self):
        while not self._stop.is_set():
            token = ""
            try:
                token = self.get_token() or ""
            except Exception as exc:  # noqa: BLE001 - an unreadable identity means not claimed yet
                log.debug("Plex details: no sidecar token: %s", exc)
            self.running = bool(token)
            if not token:
                self._wait(60)
                continue
            try:
                asked = self.run_batch(token)
                self._backoff = 0.0
            except Busy as exc:
                self._backoff = min(BACKOFF_MAX, self._backoff * 2 or BACKOFF_FIRST)
                log.info("Plex details: %s; waiting %d seconds", exc, self._backoff)
                self._stop.wait(self._backoff)
                continue
            except Exception:  # noqa: BLE001 - the worker keeps going
                log.exception("Plex details: a batch failed")
                asked = 0
                self._stop.wait(30)
            if asked:
                self._stop.wait(self.pause)
            else:
                self.save(force=True)
                self._wait(IDLE_WAIT)
                self._requeue()   # titles whose retry came due go back in the queue
        self.save(force=True)

    def _wait(self, seconds):
        self._wake.wait(seconds)
        self._wake.clear()
