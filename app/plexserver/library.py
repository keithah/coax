"""The virtual Plex catalog: the titles chosen for Plex, and every answer a Plex app reads about them.

What is in it: for each provider switched on, every title of its Plex Add all groups and every Plex hand-pick from an
available group (app.vod.plex_all / plex_picks). There are two libraries (sections), whatever the providers and
groups: Movies (every movie) and TV Shows (every show), with fixed ids (MOVIES_SECTION, SHOWS_SECTION), never 1 or 2,
which belong to the identity sidecar's two control libraries: a client the sidecar grants "Coax Movies" sees Movies
here, "Coax TV Shows" TV Shows. The groups a title is in become Genre tags on it, so apps can still filter by group.

Tiers are separate titles: a provider lists one title in up to three tiers (HD, 4K, 4K Dolby Vision;
app.providers.vod.best_copies keeps one copy per title, language and tier), and Plex shows one title per title,
language and tier, each with its own watched state, so the owner picks by title (4K Dolby Vision copies are
flagged DOVIPresent). When a better duplicate of one title, language and tier replaces a copy, the title plays
the better file but keeps the ratingKey of the oldest copy (best_copies' first_id), so watch state stays; the
left-out copies' keys and parts answer with it. A copy in another language than most of the provider's list is
labeled ("Up (FR)"). Details are looked up by the title without its labels.

Plex's own details (posters, summaries, ratings, cast) come from metadata.py's store when it has them, through
`details` (get(key), want(keys), set_catalog(catalog, prune)); the provider's data fills in until then and for episodes.

Answers are plain dicts shaped like Plex Media Server's JSON ({"MediaContainer": {...}}); to_xml() renders the same
dict as PMS XML, since Plex apps ask for both. Field names and nesting follow what stock Plex apps expect, as WonkVOD
learned them (https://github.com/WonkWorks/wonkvod, MIT): ratingKey, key, librarySectionID, Media/Part/Stream and the
rest.

Ids are stable: every ratingKey, Media, Part and Stream id is a 15-digit number derived from (provider, kind, item id),
so Plex apps keep their watch state and their links across restarts and catalog refreshes. The first digit is the
kind (1 movie, 2 show, 3 season, 4 episode, 5 Media, 6 Part, 7 video, 8 audio, 9 subtitle stream), so two kinds
never collide; all stay below 2^53, the largest whole number a JavaScript client holds exactly.

Memory: a provider's catalog file can be 200 MB parsed. It is read only to build a small record per chosen title and
let go. Episodes are never read for a list page: a show's episodes are read when a Plex app opens it (children,
allLeaves; one provider call at most, through app.providers.vod.episodes_for), and kept for the shows opened last.
When a request names an episode or a season that is not in memory (Continue Watching after a restart), the cached
episode lists are read once, from disk, to find it; that read never asks the provider. A sync that pages through a
library's seasons or episodes (type 3 or 4) gets them read once too, and they stay with the catalog's snapshot.

Media facts come from the server's prober through facts(part): None while unknown. Without them a title still lists
its Media and Part (container from the file extension, duration from the provider), so lists and play work. The
facts dict this module reads:
  {"container", "duration" (ms), "bitrate" (kbps), "size" (bytes),
   "video": [{"index", "codec", "profile", "width", "height", "frame_rate", "bit_depth", "level", "pixel_format",
              "color_space", "color_trc", "color_primaries", "default"}],
   "audio": [{"index", "codec", "profile", "channels", "sample_rate", "channel_layout", "bitrate", "language",
              "title", "default"}],
   "subtitles": [{"index", "codec", "language", "title", "default", "forced"}]}
(a few other spellings are read too: duration_ms, sampling_rate, fps, layout, a single "streams" list with "type").

View state (resume points, watched) comes from view_state.get(rating key) -> {"viewOffset", "viewCount",
"lastViewedAt"} or None; Continue Watching also needs view_state.items() -> {rating key: state} (or pairs).
"""

import functools
import hashlib
import heapq
import itertools
import logging
import math
import os
import re
import sys
import threading
import time
import urllib.parse
import xml.etree.ElementTree as ET
from collections import Counter, OrderedDict

from app.plexserver import metadata as metamod

log = logging.getLogger("coax.plex")

MOVIE, SHOW = "movie", "show"   # section kinds, as Plex names them
MOVIES_SECTION, SHOWS_SECTION = 100, 101   # the two libraries' ids: 1 and 2 stay the sidecar's
TIERS = ("hd", "4k", "dv")      # a title's versions in this order: the first gives the title its ratingKey
TIER_TITLES = {"hd": "HD", "4k": "4K", "dv": "4K Dolby Vision"}
IDENTIFIER = "com.plexapp.plugins.library"
TAG_PREFIX = "/system/bundle/media/flags/"

# Id namespaces: the leading digit of a 15-digit id.
NS_MOVIE, NS_SHOW, NS_SEASON, NS_EPISODE, NS_MEDIA, NS_PART, NS_VIDEO, NS_AUDIO, NS_SUB = range(1, 10)
NS_COLLECTION = 10   # a genre collection: NS_COLLECTION * _SPAN + section id * 10**7 + genre id
_SPAN = 10 ** 14

RECHECK_SECONDS = 15        # how often a request looks for a changed config or catalog file
SHOWS_KEPT = 300            # shows whose episodes stay in memory (the ones opened last)
FETCH_REST = 60             # seconds before a show whose episode list failed is asked for again
RANK_EVERY = 600.0   # seconds a library's ranking by rating is kept (details keep arriving)
LEAVES_IDLE = 300.0   # seconds an unused episode list (a TV sync's) stays in memory
SEARCH_PER_TYPE = 15           # /search: titles of each kind, as Plex Media Server sends
HUB_SIZE = 10               # titles per home or section hub (Plex apps fetch more through the hub's key)

_ARTICLE = re.compile(r"^(the|a|an)\s+", re.IGNORECASE)
_GENRE_SPLIT = re.compile(r"[,/|]")
_XML_BAD = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff\ud800-\udfff]")


def stable_id(namespace, *parts):
    """A deterministic id in a namespace: never moves across restarts, never meets another namespace's."""
    digest = hashlib.sha1("\x00".join(str(p) for p in parts).encode("utf-8", "surrogatepass")).digest()
    return namespace * _SPAN + int.from_bytes(digest[:8], "big") % _SPAN


def _norm(text):
    from app.ondemand import norm   # the On demand page's search form, so both searches agree
    return norm(text)


def _title_sort(title):
    """Plex's titleSort: the title without a leading 'The', 'A' or 'An'."""
    return _ARTICLE.sub("", title or "").strip() or (title or "")


def _tmdb_id(value):
    """A usable TMDB id: ASCII digits only, canonical (leading zeros stripped), not zero
    (mirrors metadata key_for; a padded/garbage/all-zero id would emit an invalid
    tmdb:// Guid, split dedup, and skip the id-based metadata lookup). No int()
    conversion: a >4300-digit hostile id must not raise."""
    s = str(value or "").strip()
    if not re.fullmatch(r"[0-9]+", s):
        return ""
    s = s.lstrip("0")
    return s if 0 < len(s) <= 19 else ""


def _int(value, default=0):
    if isinstance(value, bool):
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return default


def _genres(text):
    if not isinstance(text, str):
        return ()
    out, seen = [], set()
    for g in _GENRE_SPLIT.split(text):
        g = g.strip()
        if g and g.lower() not in seen:
            seen.add(g.lower())
            out.append(sys.intern(g))
    return tuple(out)[:5]


def _date(text):
    """A provider date as Plex's originallyAvailableAt (YYYY-MM-DD), or ''."""
    if not isinstance(text, str):
        return ""
    match = re.search(r"((?:19|20)\d\d)-(\d\d)-(\d\d)", text)
    return match.group(0) if match else ""


def _web(url):
    if not isinstance(url, str):
        return ""
    url = url.strip()
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in url):
        return ""
    return url if url.lower().startswith(("http://", "https://")) else ""


# -- records --------------------------------------------------------------------------------------------------------

class Movie:
    __slots__ = ("pid", "id", "title", "year", "sort", "hay", "added", "ext", "plot", "logo", "backdrop", "genres",
                 "tmdb", "key", "part", "media", "secs", "groups", "tags", "sections", "meta_key", "tier",
                 "plain", "first", "aliases")
    kind = "movie"

    def __init__(self, pid, item, title, year, added, groups=(), copies=(), plain=None):
        """`item` is this tier's copy (tiers are separate titles); `copies` carries its tier as copies[0];
        `plain` the title without its labels."""
        self.pid = pid
        self.id = str(item.get("id"))
        self.title = title
        self.year = _int(year)
        self.sort = _norm(title)
        self.hay = ("%s %s" % (self.sort, year or "")).strip()
        self.added = added
        self.ext = str(item.get("ext") or "mp4").lower()
        self.plot = item.get("plot") or ""
        self.logo = _web(item.get("logo"))
        self.backdrop = _web(item.get("backdrop"))
        self.genres = _genres(item.get("genre"))
        self.tmdb = _tmdb_id(item.get("tmdb"))
        self.secs = _int(item.get("secs"))
        self.first = str(item.get("first_id", self.id))   # the oldest copy's id: a better duplicate moves nothing
        self.key = stable_id(NS_MOVIE, pid, "m", self.first)
        self.part = stable_id(NS_PART, pid, "m", self.id)
        self.media = stable_id(NS_MEDIA, pid, "m", self.id)
        left_out = [str(i) for i in item.get("other_ids") or ()]
        self.aliases = tuple(stable_id(ns, pid, "m", i) for ns in (NS_MOVIE, NS_PART) for i in left_out) + \
            (stable_id(NS_MOVIE, pid, "m", self.id),) if left_out else ()
        self.groups = tuple(groups)   # the Plex groups it is in, shown as Genre tags
        self.tags = _group_tags(self.groups)
        self.sections = ()            # its section id, set by each build
        self.plain = plain or title
        self.meta_key = metamod.key_for("movie", self.plain, self.year, self.tmdb)
        self.tier = copies[0][0] if copies else "hd"


class Show:
    __slots__ = ("pid", "id", "title", "year", "sort", "hay", "added", "modified", "plot", "logo", "backdrop",
                 "genres", "tmdb", "release", "key", "m3u", "groups", "tags", "sections", "meta_key", "aliases", "plain",
                 "first", "tier")
    kind = "show"

    def __init__(self, pid, item, title, year, added, groups=(), aliases=(), plain=None, tier="hd"):
        self.pid = pid
        self.id = str(item.get("id"))
        self.title = title
        self.year = _int(year)
        self.sort = _norm(title)
        self.hay = ("%s %s" % (self.sort, year or "")).strip()
        self.added = added
        self.modified = item.get("modified") or 0
        self.plot = item.get("plot") or ""
        self.logo = _web(item.get("logo"))
        self.backdrop = _web(item.get("backdrop"))
        self.genres = _genres(item.get("genre"))
        self.tmdb = _tmdb_id(item.get("tmdb"))
        self.release = _date(item.get("release"))
        self.first = str(item.get("first_id", self.id))   # the oldest copy's id: a better duplicate moves nothing
        self.key = stable_id(NS_SHOW, self.pid, "s", self.first)
        self.m3u = None   # an M3U provider's episodes, which come with its catalog
        self.groups = tuple(groups)
        self.tags = _group_tags(self.groups)
        self.sections = ()
        self.plain = plain or title
        self.meta_key = metamod.key_for("show", self.plain, self.year, self.tmdb)
        self.tier = tier
        left_out = [str(i) for i in item.get("other_ids") or ()]
        # the ratingKeys of its other copies, and of the copy its episodes come from: they answer with this show
        self.aliases = tuple(aliases) + (tuple(stable_id(NS_SHOW, pid, "s", i) for i in left_out + [self.id])
                                         if left_out else ())


class Season:
    __slots__ = ("show", "number", "key", "episodes")
    kind = "season"

    def __init__(self, show, number):
        self.show = show
        self.number = number
        self.key = stable_id(NS_SEASON, show.pid, "s", show.first, number)
        self.episodes = []

    @property
    def title(self):
        return "Specials" if self.number == 0 else "Season %d" % self.number

    @property
    def sort(self):
        return "%05d" % self.number


class Episode:
    __slots__ = ("season", "id", "number", "title", "plot", "image", "air", "secs", "ext", "key", "part", "media",
                 "sort")
    kind = "episode"

    def __init__(self, season, ep):
        from app import vod as vodlib
        self.season = season
        self.id = str(ep.get("id"))
        self.number = _int(ep.get("episode"))
        self.title = vodlib.episode_title(ep.get("title"), season.number, self.number) or "Episode %d" % self.number
        self.plot = ep.get("plot") or ""
        self.image = _web(ep.get("image"))
        self.air = _date(ep.get("air"))
        self.secs = _int(ep.get("secs"))
        self.ext = str(ep.get("ext") or "mp4").lower()
        pid = season.show.pid
        self.key = stable_id(NS_EPISODE, pid, "e", self.id)
        self.part = stable_id(NS_PART, pid, "e", self.id)
        self.media = stable_id(NS_MEDIA, pid, "e", self.id)
        self.sort = _norm(self.title)

    @property
    def show(self):
        return self.season.show


class Episodes:
    """One show's seasons, as read from its episode list."""
    __slots__ = ("modified", "complete", "seasons", "by_key", "failed_at")

    def __init__(self, show, raw, complete):
        self.modified = show.modified
        self.complete = complete
        self.failed_at = 0.0
        seasons, seen = {}, set()
        for ep in sorted((e for e in (raw or []) if isinstance(e, dict)),
                         key=lambda e: (_int(e.get("season")), _int(e.get("episode")))):
            number, index = _int(ep.get("season")), _int(ep.get("episode"))
            if index <= 0 or abs(number) > 10 ** 6 or abs(index) > 10 ** 6 \
                    or (number, index) in seen or ep.get("id") is None:
                continue
            seen.add((number, index))
            season = seasons.get(number)
            if season is None:
                season = seasons[number] = Season(show, number)
            season.episodes.append(Episode(season, ep))
        self.seasons = [seasons[n] for n in sorted(seasons, key=lambda n: (n == 0, n))]   # Specials last
        self.by_key = {}
        for season in self.seasons:
            self.by_key[season.key] = season
            for episode in season.episodes:
                self.by_key[episode.key] = episode
                self.by_key[episode.part] = episode

    @property
    def leaves(self):
        return sum(len(s.episodes) for s in self.seasons)


def _leaf_ids(show, raw):
    """(seasons, episodes, [season, episode and part ids]) of a show's episode list by Episodes' rules, without
    building it: the id index of a whole catalog holds numbers, not titles and plots."""
    seen, ids = set(), []
    for ep in raw or []:
        if not isinstance(ep, dict):
            continue
        number, index = _int(ep.get("season")), _int(ep.get("episode"))
        if index <= 0 or abs(number) > 10 ** 6 or abs(index) > 10 ** 6 \
                or (number, index) in seen or ep.get("id") is None:
            continue
        seen.add((number, index))
        eid = str(ep.get("id"))
        ids += [stable_id(NS_EPISODE, show.pid, "e", eid), stable_id(NS_PART, show.pid, "e", eid)]
    seasons = {number for number, _index in seen}
    ids += [stable_id(NS_SEASON, show.pid, "s", show.first, number) for number in seasons]
    return len(seasons), len(seen), ids


@functools.lru_cache(maxsize=4096)
def _group_tags(groups):
    """A title's groups (a tuple) as Genre tags: the group names without the provider's prefixes. Titles share a
    few group lists, so a build of a big catalog cleans each list once and its titles share one tuple."""
    from app.names import clean_name
    return tuple(OrderedDict.fromkeys(sys.intern(clean_name(g) or g) for g in groups))


class Section:
    """One library: every movie, or every show."""
    __slots__ = ("id", "kind", "title", "pid", "group", "uuid", "items")

    def __init__(self, sid, kind, title, pid, group):
        self.id = sid
        self.kind = kind
        self.title = title
        self.pid = pid
        self.group = group
        digest = hashlib.sha1(("%s\x00%s\x00%s" % (pid, kind, group)).encode("utf-8")).hexdigest()
        self.uuid = "%s-%s-%s-%s-%s" % (digest[:8], digest[8:12], digest[12:16], digest[16:20], digest[20:32])
        self.items = []   # newest first

    @property
    def number(self):
        """Plex's type number for the section's titles (1 movie, 2 show)."""
        return 1 if self.kind == MOVIE else 2


class Snapshot:
    """Every chosen title, indexed. Built whole and swapped in, so a request never sees half a rebuild."""

    def __init__(self):
        self.movies = []        # newest first
        self.shows = []
        self.sections = OrderedDict()   # section id -> Section: Movies, then TV Shows
        self.by_key = {}        # ratingKey or part id -> Movie | Show
        self.stamps = {}        # pid -> (catalog file stamp, selection) it was built from
        self.per_pid = {}       # pid -> ([Movie], [Show]) to reuse when a provider did not change
        self._sorted = {}
        self._lock = threading.Lock()
        self.leaves = {}        # section id -> (episode lists' stamp, [Season], [Episode]): see _known_leaves
        self.leaves_lock = threading.Lock()
        self.leaves_used = {}   # section id -> when a sync last read its episode list
        self.generation = 0

    def ordered(self, section, sort):
        """A section's titles (or every movie or show, for MOVIE and SHOW) in a sort order, computed once per
        snapshot."""
        # "movie.addedAt:desc" (a type prefix) and "addedAt:desc,titleSort" (more keys, the first decides) as Plex
        field, _, direction = (sort or "titleSort").split(",")[0].strip().partition(":")
        field = field.rpartition(".")[2]
        field = field if field in ("titleSort", "addedAt", "year", "originallyAvailableAt", "title", "id") \
            else "titleSort"
        cache_key = (section, field, direction == "desc")
        with self._lock:
            hit = self._sorted.get(cache_key)
        if hit is not None:
            return hit
        if section == MOVIE:
            items = self.movies
        elif section == SHOW:
            items = self.shows
        else:
            items = self.sections[section].items if section in self.sections else []
        if field == "addedAt":
            out = sorted(items, key=lambda t: (t.added, t.sort, t.key), reverse=direction == "desc")
        elif field in ("year", "originallyAvailableAt"):
            out = sorted(items, key=lambda t: (t.year, t.sort, t.key), reverse=direction == "desc")
        elif field == "id":
            out = sorted(items, key=lambda t: t.key, reverse=direction == "desc")
        else:
            out = sorted(items, key=lambda t: (t.sort, t.year, t.key), reverse=direction == "desc")
        with self._lock:
            self._sorted[cache_key] = out
        return out


# -- the library ----------------------------------------------------------------------------------------------------

class PlexLibrary:
    def __init__(self, get_config, base_url_fn, facts=None, view_state=None, details=None):
        self.get_config = get_config
        self.base_url_fn = base_url_fn
        self.facts = facts
        self.view_state = view_state
        self.details = details           # metadata.MetadataSync, or None: provider data only
        self._snap = None
        self._checked = 0.0
        self._build_lock = threading.Lock()
        self._lock = threading.Lock()
        self._episodes = OrderedDict()   # (pid, show id) -> Episodes, the shows opened last
        self._where = {}                  # season, episode or part id -> (pid, show id)
        self._leaves = {}                 # (pid, show id) -> (seasons, episodes), once known
        self._ranks = {}                  # (snapshot generation, section id) -> (when, titles best rated first)
        self._genre_names = {}            # genre id -> genre name (lower case), as the genre filter takes it
        self._leaves_stamp = 0            # moves when an episode list opened later changes what is known
        self._scanned = {}              # (pid, signature) -> Event set once its cached episode lists were read

    # -- building --

    def refresh(self):
        """Rebuild the indexes from the config and the catalog files. Providers whose file and choices did not
        change keep their records, so a config save does not read every catalog again."""
        with self._build_lock:
            self._snap = self._build(self._snap)
            self._checked = time.monotonic()
        if self.facts is not None and hasattr(self.facts, "prune"):
            try:
                self.facts.prune({str(k) for k in self._snap.by_key})
            except Exception:  # noqa: BLE001 - the cache prune is a bonus; the library serves without it
                log.exception("Plex library: could not prune the media facts cache")

    def _current(self):
        snap = self._snap
        if snap is None or time.monotonic() - self._checked > RECHECK_SECONDS:
            with self._build_lock:
                if self._snap is None or time.monotonic() - self._checked > RECHECK_SECONDS:
                    self._checked = time.monotonic()
                    if self._snap is None or self._changed(self._snap):
                        self._snap = self._build(self._snap)
            snap = self._snap
        return snap

    def _providers(self):
        config = self.get_config() or {}
        return [p for p in config.get("providers") or []
                if isinstance(p, dict) and p.get("id") is not None and p.get("enabled", True) is not False]

    def provider(self, pid):
        return next((p for p in self._providers() if str(p.get("id")) == str(pid)), None)

    @staticmethod
    def _signature(provider):
        from app import vod as vodlib
        from app.providers import vod as vodcat
        path = vodcat.cache_path(provider["id"])
        try:
            st = os.stat(path)
            stamp = (st.st_mtime, st.st_size)
        except OSError:
            stamp = None
        avail_m, avail_s = vodlib.selected(provider)
        all_m, all_s = vodlib.plex_all(provider)
        pick_m, pick_s = vodlib.plex_picks(provider)
        choice = (tuple(sorted(avail_m)), tuple(sorted(avail_s)), tuple(sorted(all_m)), tuple(sorted(all_s)),
                  tuple(sorted(pick_m)), tuple(sorted(pick_s)), provider.get("type") or "xtream")
        return stamp, choice

    def _changed(self, snap):
        # The VOD switch itself: flipping it empties (or repopulates) the snapshot on the
        # next recheck instead of serving the previous switch state's titles. While off,
        # provider signatures are not part of the comparison (the build stamps none), so
        # a live-only snapshot is stable instead of rebuilding on every recheck.
        enabled = bool(((self.get_config() or {}).get("plex") or {}).get("enabled", True))
        signatures = {str(p["id"]): self._signature(p) for p in self._providers()} if enabled else {}
        signatures["__plex_enabled__"] = enabled
        return signatures != snap.stamps

    def _build(self, previous):
        from app import vod as vodlib
        from app.providers import vod as vodcat
        snap = Snapshot()
        snap.generation = (previous.generation + 1) if previous else 1
        # VOD off (live-only mode): the snapshot is empty however the picks read — the
        # listener runs for Live TV, but no title is published. Live TV reaches Plex
        # through the sidecar passthrough, never through this library. A config with no
        # plex block at all (direct library use) keeps the old trust-the-picks behaviour.
        plex_cfg = (self.get_config() or {}).get("plex") or {}
        providers = self._providers() if plex_cfg.get("enabled", True) else []
        snap.stamps["__plex_enabled__"] = bool(plex_cfg.get("enabled", True))
        unread = False
        for provider in providers:
            pid = str(provider["id"])
            signature = self._signature(provider)
            snap.stamps[pid] = signature
            if previous is not None and previous.stamps.get(pid) == signature and pid in previous.per_pid:
                movies, shows = previous.per_pid[pid]
            else:
                movies, shows = self._read_provider(provider, signature[0], vodlib, vodcat)
            snap.per_pid[pid] = (movies, shows)
            if not (movies or shows) and any(signature[1][:6]):
                unread = True   # groups chosen, nothing read (catalog missing or unreadable): details keep their cache
            snap.movies.extend(movies)
            snap.shows.extend(shows)
        for item in snap.movies + snap.shows:
            if item.key in snap.by_key:
                log.warning("Plex id collision on %s (provider %s, %s %s); the first title keeps it",
                            item.key, item.pid, item.kind, item.id)
                continue
            snap.by_key[item.key] = item
            # a movie's part id and its left-out copies' keys, a show's other copies' keys: all answer with it
            others = ([item.part] + list(item.aliases) if item.kind == "movie" else item.aliases)
            for key in others:
                snap.by_key.setdefault(key, item)
        snap.movies.sort(key=lambda t: (-t.added, t.sort))
        snap.shows.sort(key=lambda t: (-t.added, t.sort))
        self._sections(snap)
        live = {(show.pid, show.id) for show in snap.shows}
        with self._lock:   # a show taken out (or its provider switched off) leaves search and the id index too
            for key in [k for k in self._episodes if k not in live]:
                del self._episodes[key]
            self._leaves = {k: v for k, v in self._leaves.items() if k in live}
            self._where = {k: v for k, v in self._where.items() if v in live}
            self._scanned = {m: done for m, done in self._scanned.items() if snap.stamps.get(m[0]) == m[1]}
        for show in snap.shows:
            if show.m3u is not None:
                self._remember(show, Episodes(show, show.m3u, True))
        log.info("Plex library: %d movies, %d shows in %d libraries from %d providers", len(snap.movies),
                 len(snap.shows), len(snap.sections), len(snap.per_pid))
        if self.details is not None:
            try:
                self.details.set_catalog({t.meta_key: {"kind": t.kind, "title": t.plain, "year": t.year,
                                                        "tmdb": t.tmdb} for t in snap.movies + snap.shows},
                                         prune=not unread)
            except Exception:  # noqa: BLE001 - details are a bonus; the library serves without them
                log.exception("Plex library: could not hand the titles to the details worker")
        return snap

    @staticmethod
    def _sections(snap):
        """The two libraries, Movies and TV Shows, of every provider's titles; every title notes its own."""
        for sid, kind, title, items in ((MOVIES_SECTION, MOVIE, "Movies", snap.movies),
                                        (SHOWS_SECTION, SHOW, "TV Shows", snap.shows)):
            section = Section(sid, kind, title, "coax", kind)
            # already newest first; a title that lost an id collision is listed nowhere
            section.items = [item for item in items if snap.by_key.get(item.key) is item]
            snap.sections[sid] = section
            for item in items:
                item.sections = (sid,)

    def _read_provider(self, provider, stamp, vodlib, vodcat):
        """The provider's chosen titles as small records; its catalog is let go right after."""
        pid = str(provider["id"])
        vod = vodcat.load(pid) if stamp else None
        if not vod:
            return [], []
        avail_m, avail_s = (set(g) for g in vodlib.selected(provider))
        all_m, all_s = vodlib.plex_all(provider)
        pick_m, pick_s = vodlib.plex_picks(provider)
        fallback = int(stamp[0]) if stamp else 0   # a provider without dates: the catalog's own date, stable

        def chosen(item, avail, everything, picked):
            """The groups the title is sent to Plex by (its Genre tags): its Add all groups, and every available
            group of a hand-pick. Empty: not in Plex."""
            groups = [g for g in item.get("groups") or () if isinstance(g, str)]
            out = [g for g in groups if g in everything]
            if str(item.get("id")) in picked or any(str(i) in picked for i in item.get("other_ids") or ()):
                out += [g for g in groups if g in avail and g not in out]
            return list(OrderedDict.fromkeys(out))

        def titles(items, kind, avail, everything, picked):
            """(groups, [(tier, item)] best tier first) for each Plex title: one per title and language. Most titles
            have a single copy; only one with more gets a list of them, so a big catalog makes few objects."""
            first, more, seen = {}, {}, set()
            for item in items or []:
                if item.get("id") is None or item["id"] in seen:
                    continue
                groups = chosen(item, avail, everything, picked)
                if not groups:
                    continue
                seen.add(item["id"])
                key = vodcat._title_key(item, kind)
                # one title per title, language and tier: the 4K and Dolby Vision copies are titles of their own
                # ("Title (4K)"), each with its own watched state, as the owner wants to pick them
                key = (key, vodcat.copy_language(item), vodcat.copy_tier(item)) if key else ("id", item["id"])
                if key in first:
                    more.setdefault(key, []).append((groups, item))
                else:
                    first[key] = (groups, item)
            for key, (groups, item) in first.items():
                if key not in more:
                    yield groups, ((vodcat.copy_tier(item), item),)
                    continue
                merged, copies = list(groups), {}
                for mine, copy in [(groups, item)] + more[key]:
                    merged += [g for g in mine if g not in merged]
                    copies.setdefault(vodcat.copy_tier(copy), copy)   # one copy per tier: the first
                yield merged, sorted(copies.items(), key=lambda c: TIERS.index(c[0]))

        def labeled(item, year, main):
            """(title as shown, title without labels, year). The provider's language tag moves behind the title, for
            a copy in another language than `main`, and its tier words become the one tier label."""
            raw, language = str(item.get("name") or ""), vodcat.copy_language(item)
            tag = vodcat._LANG.match(raw)
            if tag and tag.group(1).lower() == language and not tag.group(1).istitle():
                raw = raw[tag.end():]
            plain, year = vodcat.title_year(raw, year)
            plain = vodlib.untier(vodlib.tier_title(plain, item))
            title = "%s (%s)" % (plain, language.upper()) if language not in ("", main) else plain
            return vodlib.tier_title(title, item), plain, year

        def main_language(items):
            """The language most of the list carries, from the whole list so that picking titles renames nothing."""
            counts = Counter(vodcat.copy_language(item) for item in items or () if isinstance(item, dict))
            return counts.most_common(1)[0][0] if counts else ""

        movies, shows = [], []
        main = main_language(vod.get("movies"))
        for groups, copies in titles(vod.get("movies"), "m", avail_m, all_m, pick_m):
            item = copies[0][1]
            title, plain, year = labeled(item, item.get("year"), main)
            movies.append(Movie(pid, item, title, year, _int(item.get("added")) or fallback, groups, copies, plain))
        m3u = (provider.get("type") or "xtream").lower() != "xtream"
        stored = (vod.get("episodes") or {}) if m3u else {}
        main = main_language(vod.get("series"))
        for groups, copies in titles(vod.get("series"), "s", avail_s, all_s, pick_s):
            item = copies[0][1]   # this tier's copy gives the show its episodes (tiers are separate titles)
            year = item.get("year") or (re.search(r"(?:19|20)\d\d", item.get("release") or "") or [""])[0]
            title, plain, year = labeled(item, year, main)
            show = Show(pid, item, title, year, _int(item.get("modified")) or fallback, groups, (), plain,
                        copies[0][0])
            if m3u:
                show.m3u = stored.get(show.id) or []
            shows.append(show)
        return movies, shows

    # -- episodes --

    def _remember(self, show, episodes):
        key = (show.pid, show.id)
        with self._lock:
            self._episodes[key] = episodes
            self._episodes.move_to_end(key)
            while len(self._episodes) > SHOWS_KEPT:
                self._episodes.popitem(last=False)
            for k in episodes.by_key:
                self._where[k] = key
            counts = (len(episodes.seasons), episodes.leaves)
            if self._leaves.get(key) != counts:
                self._leaves_stamp += 1
            self._leaves[key] = counts

    def episodes(self, show, fetch=False):
        """A show's seasons and episodes. fetch=True may ask the provider for this one show's list (when the cached
        one is missing or older than the show); fetch=False answers from memory and the disk cache only."""
        key = (show.pid, show.id)
        with self._lock:
            hit = self._episodes.get(key)
            if hit is not None:
                self._episodes.move_to_end(key)
        if hit is not None and (hit.complete or not fetch or time.time() - hit.failed_at < FETCH_REST) \
                and hit.modified == show.modified:
            return hit
        if show.m3u is not None:
            built = Episodes(show, show.m3u, True)
            self._remember(show, built)
            return built
        provider = self.provider(show.pid)
        if provider is None:
            return hit or Episodes(show, [], False)
        from app.providers import vod as vodcat
        info = {}
        try:
            found = vodcat.episodes_for(provider, [{"id": show.id, "modified": show.modified}], fetch=fetch,
                                        max_fetch=1, info=info)
        except Exception as exc:   # a broken cache file or panel answer must not break browsing
            log.warning("Plex library: episodes of series %s (provider %s) not read: %s", show.id, show.pid, exc)
            found, info = {}, {"left": 1}
        built = Episodes(show, found.get(show.id) or [], not info.get("left"))
        if fetch and not built.complete:
            built.failed_at = time.time()
        self._remember(show, built)
        return built

    def _cached(self, pid, shows):
        """{show id: Episodes} for these shows of one provider, from memory and one read of the disk cache (never
        the provider). Also notes where each season and episode id lives and every show's counts."""
        out, missing = {}, []
        for show in shows:
            with self._lock:
                hit = self._episodes.get((show.pid, show.id))
            if hit is not None and hit.modified == show.modified:
                out[show.id] = hit
            elif show.m3u is not None:
                out[show.id] = Episodes(show, show.m3u, True)
            else:
                missing.append(show)
        provider = self.provider(pid) if missing else None
        if provider is not None:
            from app.providers import vod as vodcat
            try:
                found = vodcat.episodes_for(provider, [{"id": s.id, "modified": s.modified} for s in missing],
                                            fetch=False)
            except Exception as exc:   # a broken cache file must not break browsing
                log.warning("Plex library: cached episode lists of provider %s not read: %s", pid, exc)
                found = {}
            for show in missing:
                if found.get(show.id):
                    out[show.id] = Episodes(show, found[show.id], False)
        with self._lock:
            for show in shows:
                built = out.get(show.id)
                if built is None:
                    continue
                where = (show.pid, show.id)   # one tuple per show, shared by its seasons, episodes and parts
                for k in built.by_key:
                    self._where[k] = where
                self._leaves[(show.pid, show.id)] = (len(built.seasons), built.leaves)
        return out

    def _index(self, pid, shows):
        """Note where each season, episode and part id of these shows lives, and each show's counts, from memory and
        one read of the disk cache (never the provider). Only ids are kept: no Episodes are built."""
        raws, missing = {}, []
        for show in shows:
            with self._lock:
                hit = self._episodes.get((show.pid, show.id))
            if hit is not None and hit.modified == show.modified:
                continue   # remembered: its ids are noted already
            if show.m3u is not None:
                raws[show.id] = show.m3u
            else:
                missing.append(show)
        provider = self.provider(pid) if missing else None
        if provider is not None:
            from app.providers import vod as vodcat
            try:
                raws.update(vodcat.episodes_for(provider, [{"id": s.id, "modified": s.modified} for s in missing],
                                                fetch=False))
            except Exception as exc:   # a broken cache file must not break browsing
                log.warning("Plex library: cached episode lists of provider %s not read: %s", pid, exc)
        with self._lock:
            for show in shows:
                if not raws.get(show.id):
                    continue
                where = (show.pid, show.id)
                seasons, leaves, ids = _leaf_ids(show, raws[show.id])
                for k in ids:
                    self._where[k] = where
                self._leaves[where] = (seasons, leaves)

    def _scan(self, snap):
        """Find seasons and episodes that are not in memory: note where each id of the chosen shows lives, once per
        provider catalog and choice (another provider's change or a config save does not read the lists again)."""
        for pid, (_movies, shows) in snap.per_pid.items():
            mark = (pid, snap.stamps.get(pid))
            with self._lock:
                if not shows:
                    continue
                done = self._scanned.get(mark)
                mine = done is None
                if mine:
                    done = self._scanned[mark] = threading.Event()
            if not mine:
                done.wait(60)   # another request is reading this provider's lists: its answer is ours too
                continue
            try:
                self._index(pid, shows)
            except BaseException:
                # Poisoned scans must not stick: drop the marker (waiters wake and miss
                # this round) so the NEXT lookup retries the index instead of 404ing
                # until the catalog signature happens to change.
                with self._lock:
                    if self._scanned.get(mark) is done:
                        self._scanned.pop(mark, None)
                raise
            finally:
                done.set()

    def _lookup(self, key, scan=True):
        """The Movie, Show, Season or Episode with this ratingKey (or the movie or episode with this part id)."""
        key = _int(key, None)
        if key is None:
            return None
        snap = self._current()
        item = snap.by_key.get(key)
        if item is not None:
            return item
        if key // _SPAN not in (NS_SEASON, NS_EPISODE, NS_PART):
            return None
        with self._lock:
            where = self._where.get(key)
        if where is None and scan:
            self._scan(snap)
            with self._lock:
                where = self._where.get(key)
        if where is None:
            return None
        show = snap.by_key.get(stable_id(NS_SHOW, where[0], "s", where[1]))
        if show is None:
            return None
        return self.episodes(show).by_key.get(key)

    # -- shared pieces --

    def _state(self, key):
        if self.view_state is None:
            return {}
        try:
            return self.view_state.get(str(key)) or {}
        except Exception as exc:
            log.warning("Plex library: view state of %s not read: %s", key, exc)
            return {}

    def _facts(self, part):
        if self.facts is None:
            return None
        try:
            return self.facts(part)
        except Exception as exc:
            log.warning("Plex library: media facts of part %s not read: %s", part.get("id"), exc)
            return None

    @staticmethod
    def _image(key, which):
        return "/photo/coax/%s/%s" % (which, key) if which else None

    def _names(self, item):
        """The picture names of a movie or show: ("thumb", "art") for the provider's pictures, ("poster",
        "backdrop") once Plex's are known, so an app that cached the provider's picture fetches the new one."""
        meta = self._meta(item) or {}
        poster = "poster" if meta.get("thumb") else "thumb" if getattr(item, "logo", None) else None
        backdrop = "backdrop" if meta.get("art") else "art" if getattr(item, "backdrop", None) or poster else None
        return poster, backdrop   # None: the title has no such picture, so none is advertised

    def _meta(self, item):
        """Plex's details for a movie or show, or None."""
        if self.details is None:
            return None
        try:
            return self.details.get(item.meta_key)
        except Exception as exc:  # noqa: BLE001 - details are a bonus
            log.warning("Plex library: details of %s not read: %s", item.key, exc)
            return None

    def _want(self, items):
        """Ask the details worker for these titles first: what a Plex app is showing right now."""
        if self.details is None:
            return
        keys = [(i.show if i.kind in ("season", "episode") else i).meta_key for i in items]
        try:
            self.details.want(keys)
        except Exception as exc:  # noqa: BLE001
            log.warning("Plex library: details not queued: %s", exc)

    def _genres(self, item):
        """A title's genres: Plex's when known (the details show those), else the provider's, else its groups that are
        genres. Real genres only: other group names are no genre."""
        meta = self._meta(item) if item.kind in ("movie", "show") else None
        genres = tuple(meta["Genre"]) if meta and meta.get("Genre") else getattr(item, "genres", ())
        # Plus the provider groups that are genres ("Comedy", "Action & Adventure"), never the others ("Netflix",
        # "2025 Releases", "4K Movies").
        known = {g.lower() for g in genres}
        return genres + tuple(OrderedDict.fromkeys(GENRE_NAMES[t.lower()] for t in getattr(item, "tags", ())
                                                   if t.lower() in GENRE_NAMES and t.lower() not in known))

    def _merge(self, out, item, detail):
        """Plex's details over the provider's, where Plex has them. External ids go on lists too (includeGuids)."""
        guids = [g for g in self._guids(item) if not g.startswith("plex://")]
        if guids:
            out["Guid"] = [{"id": g} for g in guids]
        meta = self._meta(item)
        if not meta:
            return
        for name in ("summary", "contentRating", "rating", "ratingImage", "audienceRating", "audienceRatingImage",
                     "originallyAvailableAt"):
            if meta.get(name) not in (None, ""):
                out[name] = meta[name]
        if not out.get("year") and meta.get("year"):
            out["year"] = _int(meta["year"])   # Plex's genres are in out already (_genres)
        if not detail:
            return
        for name in ("studio", "tagline"):
            if meta.get(name):
                out[name] = meta[name]
        if meta.get("Role"):
            out["Role"] = [dict(r, id=_tag_id(r["tag"])) for r in meta["Role"]]
        if meta.get("Director"):
            out["Director"] = [dict(d, id=_tag_id(d["tag"])) for d in meta["Director"]]

    def _section_of(self, item, sid=None):
        """The section an answer names for a title: the one asked about, else the first it is in."""
        if sid is not None:
            return sid
        if item.kind in ("season", "episode"):
            item = item.show
        return item.sections[0] if item.sections else None

    def _container(self, sid, items, **extra):
        out = {"size": len(items), "allowSync": False, "identifier": IDENTIFIER, "mediaTagPrefix": TAG_PREFIX,
               "mediaTagVersion": 1}
        fields = self._section_fields(sid)
        fields.pop("librarySectionKey", None)
        out.update(fields)
        out.update({k: v for k, v in extra.items() if v is not None})
        out["Metadata"] = items
        return {"MediaContainer": out}

    def _section_fields(self, sid):
        snap = self._snap
        section = snap.sections.get(sid) if snap is not None and sid is not None else None
        if section is None:
            return {}
        return {"librarySectionID": sid, "librarySectionKey": "/library/sections/%d" % sid,
                "librarySectionTitle": section.title, "librarySectionUUID": section.uuid}

    def _watch(self, out, key):
        state = self._state(key)
        if _int(state.get("viewOffset")) > 0:
            out["viewOffset"] = _int(state["viewOffset"])
        if _int(state.get("viewCount")) > 0:
            out["viewCount"] = _int(state["viewCount"])
        if _int(state.get("lastViewedAt")) > 0:
            out["lastViewedAt"] = _int(state["lastViewedAt"])
        return state

    # -- items --

    def _movie(self, movie, detail=False, sid=None):
        key = str(movie.key)
        duration = movie.secs * 1000 if movie.secs > 0 else 0
        part = self._part_info(movie)
        facts = self._facts(part)
        if facts:
            duration = _int(facts.get("duration") or facts.get("duration_ms")) or duration
        if not duration:   # Plex's running time stands in until the file has been read
            duration = _int((self._meta(movie) or {}).get("duration"))
        thumb, art = self._names(movie)
        out = {"ratingKey": key, "key": "/library/metadata/" + key, "guid": "coax://movie/%s/%s" % (movie.pid, movie.first),
               "type": "movie", "title": movie.title, "titleSort": _title_sort(movie.title), "summary": movie.plot,
               "thumb": self._image(key, thumb), "art": self._image(key, art), "addedAt": movie.added,
               "updatedAt": self._updated(movie)}
        if movie.year:
            out["year"] = movie.year
        if duration:
            out["duration"] = duration
        out.update(self._section_fields(self._section_of(movie, sid)))
        self._watch(out, key)
        out["Media"] = [self._media(movie, part, facts, duration, detail)]
        if movie.tier != "hd":   # the title label (4K, 4K Dolby Vision) and the DV flag: tiers are separate titles
            _label(out["Media"][0], movie.tier)
        out["Image"] = [{"alt": movie.title, "type": "coverPoster", "url": out["thumb"]},
                        {"alt": movie.title, "type": "background", "url": out["art"]}]
        genres = self._genres(movie)
        if genres:
            out["Genre"] = [_genre_tag(g) for g in genres]
        self._merge(out, movie, detail)
        return out

    def _show(self, show, detail=False, episodes=None, sid=None):
        key = str(show.key)
        thumb, art = self._names(show)
        out = {"ratingKey": key, "key": "/library/metadata/%s/children" % key,
               "guid": "coax://show/%s/%s" % (show.pid, show.first), "type": "show", "title": show.title,
               "titleSort": _title_sort(show.title), "summary": show.plot, "index": 1,
               "thumb": self._image(key, thumb), "art": self._image(key, art), "addedAt": show.added,
               "updatedAt": self._updated(show)}
        if show.year:
            out["year"] = show.year
        if show.release:
            out["originallyAvailableAt"] = show.release
        out.update(self._section_fields(self._section_of(show, sid)))
        if episodes is not None:
            out["childCount"] = len(episodes.seasons)
            out["leafCount"] = episodes.leaves
            out["viewedLeafCount"] = sum(1 for s in episodes.seasons for e in s.episodes if self._watched(e.key))
        else:
            out["childCount"], out["leafCount"], out["viewedLeafCount"] = self._show_counts(show)
        out["Image"] = [{"alt": show.title, "type": "coverPoster", "url": out["thumb"]},
                        {"alt": show.title, "type": "background", "url": out["art"]}]
        genres = self._genres(show)
        if genres:
            out["Genre"] = [_genre_tag(g) for g in genres]
        self._merge(out, show, detail)
        return out

    def _watched(self, key):
        return _int(self._state(key).get("viewCount")) > 0

    def _updated(self, item):
        """A title's updatedAt: when it was added, or when Plex's details for it were stored, whichever is later.
        Seasons and episodes carry their show's."""
        title = item.show if item.kind in ("season", "episode") else item
        stored = 0
        if self.details is not None and hasattr(self.details, "stored_at"):
            try:
                stored = _int(self.details.stored_at(title.meta_key))
            except Exception as exc:  # noqa: BLE001 - details are a bonus
                log.warning("Plex library: details time of %s not read: %s", title.key, exc)
        return max(title.added or 0, stored)

    def _viewed_by_show(self):
        """{(pid, show id): watched episodes} from the view state, for shows whose episodes are not in memory."""
        out = {}
        if self.view_state is None or not hasattr(self.view_state, "items"):
            return out
        try:
            states = self.view_state.items()
            states = states.items() if isinstance(states, dict) else states
        except Exception as exc:
            log.warning("Plex library: view state not listed: %s", exc)
            return out
        with self._lock:
            for key, state in states:
                key = _int(key, None)
                if key is None or key // _SPAN != NS_EPISODE or _int((state or {}).get("viewCount")) <= 0:
                    continue
                where = self._where.get(key)
                if where is not None:
                    out[where] = out.get(where, 0) + 1
        return out

    def _show_counts(self, show, viewed=None):
        """(childCount, leafCount, viewedLeafCount) of a show: from its episodes in memory, else from the counts
        noted from the disk cache, else (0, 0, 0)."""
        with self._lock:
            held = self._episodes.get((show.pid, show.id))
            counts = self._leaves.get((show.pid, show.id))
        if held is not None and held.modified == show.modified:
            return (len(held.seasons), held.leaves,
                    sum(1 for s in held.seasons for e in s.episodes if self._watched(e.key)))
        if not counts:
            return 0, 0, 0
        if viewed is None:
            viewed = self._viewed_by_show()
        return counts[0], counts[1], min(viewed.get((show.pid, show.id), 0), counts[1])

    def _guids(self, item):
        """Every id a title answers to: coax's own, Plex's and the external ones (tmdb://, imdb://, tvdb://)."""
        title = item.show if item.kind in ("season", "episode") else item
        meta = (self._meta(title) or {}) if item.kind in ("movie", "show") else {}
        out = list(meta.get("Guid") or [])
        if getattr(item, "tmdb", "") and "tmdb://" + item.tmdb not in out:
            out.append("tmdb://" + item.tmdb)
        if meta.get("plex_guid"):
            out.append(meta["plex_guid"])
        return out

    def _season(self, season, sid=None):
        show, key, show_key = season.show, str(season.key), str(season.show.key)
        thumb, art = self._names(show)   # a season shows its show's pictures
        out = {"ratingKey": key, "key": "/library/metadata/%s/children" % key,
               "guid": "coax://season/%s/%s/%d" % (show.pid, show.first, season.number), "type": "season",
               "title": season.title, "index": season.number, "summary": "",
               "parentRatingKey": show_key, "parentKey": "/library/metadata/" + show_key,
               "parentGuid": "coax://show/%s/%s" % (show.pid, show.first), "parentTitle": show.title,
               "parentThumb": self._image(show_key, thumb), "parentIndex": 1,
               "thumb": self._image(key, thumb), "art": self._image(show_key, art),
               "leafCount": len(season.episodes),
               "viewedLeafCount": sum(1 for e in season.episodes if self._watched(e.key)),
               "addedAt": show.added, "updatedAt": self._updated(show)}
        if show.year:
            out["parentYear"] = show.year
        out.update(self._section_fields(self._section_of(season, sid)))
        return out

    def _episode(self, episode, detail=False, sid=None):
        season, show = episode.season, episode.show
        key, season_key, show_key = str(episode.key), str(season.key), str(show.key)
        duration = episode.secs * 1000 if episode.secs > 0 else 0
        part = self._part_info(episode)
        facts = self._facts(part)
        if facts:
            duration = _int(facts.get("duration") or facts.get("duration_ms")) or duration
        thumb, art = self._names(show)
        # without its own picture an episode shows the show's backdrop, so its name follows the show's
        own = "backdrop" if not episode.image and art == "backdrop" else "thumb"
        out = {"ratingKey": key, "key": "/library/metadata/" + key, "guid": "coax://episode/%s/%s" % (show.pid, episode.id),
               "type": "episode", "title": episode.title, "titleSort": episode.title, "summary": episode.plot,
               "index": episode.number, "parentIndex": season.number,
               "parentRatingKey": season_key, "parentKey": "/library/metadata/" + season_key,
               "parentGuid": "coax://season/%s/%s/%d" % (show.pid, show.first, season.number),
               "parentTitle": season.title, "parentThumb": self._image(season_key, thumb),
               "grandparentRatingKey": show_key, "grandparentKey": "/library/metadata/" + show_key,
               "grandparentGuid": "coax://show/%s/%s" % (show.pid, show.first), "grandparentTitle": show.title,
               "grandparentThumb": self._image(show_key, thumb), "grandparentArt": self._image(show_key, art),
               "thumb": self._image(key, own), "art": self._image(show_key, art),
               "addedAt": show.added, "updatedAt": self._updated(show)}
        if episode.air:
            out["originallyAvailableAt"] = episode.air
            out["year"] = _int(episode.air[:4])
        if duration:
            out["duration"] = duration
        out.update(self._section_fields(self._section_of(episode, sid)))
        self._watch(out, key)
        out["Media"] = [self._media(episode, part, facts, duration, detail)]
        if show.tier != "hd":
            _label(out["Media"][0], show.tier)
        out["Image"] = [{"alt": episode.title, "type": "snapshot", "url": out["thumb"]}]
        return out

    def _media(self, item, part, facts, duration, detail):
        """Media and Part for a movie (or one of its other Versions) or an episode: what is known of the file, always
        enough to list and play."""
        ext = item.ext or "mp4"
        container = (facts or {}).get("container") or ext
        part_out = {"id": item.part, "key": "/library/parts/%d/file.%s" % (item.part, ext),
                    "file": "/coax/%s/%s/%s.%s" % (part["provider_id"], part["kind"], part["item_id"], ext),
                    "container": container, "has64bitOffsets": False, "optimizedForStreaming": False}
        media = {"id": item.media, "container": container, "optimizedForStreaming": 0, "has64bitOffsets": False}
        if duration:
            media["duration"] = part_out["duration"] = duration
        if facts:
            self._apply_facts(media, part_out, facts, part, detail)
        media["Part"] = [part_out]
        return media

    def _language_names(self):
        """Every code of Settings' Audio language ("eng", "en", ...), or an empty set when none is set."""
        wanted = str((self.get_config() or {}).get("audio_language") or "").lower()
        if not wanted:
            return set()
        from app import config as configmod
        entry = next((l for l in configmod.languages()["languages"]
                      if wanted == l["code"] or wanted in l.get("aliases", ())), None)
        return {wanted} | ({entry["code"], *entry.get("aliases", ())} if entry else set())

    def _preferred_audio(self, audio):
        """The index of the audio track a title plays with: the one in Settings' Audio language when the file has it
        (a provider's file may list another language first and mark it default), else the file's default track."""
        names = self._language_names()
        if names:
            for i, a in enumerate(audio):
                if str(_get(a, "languageCode", "language") or "").lower() in names:
                    return i
        return next((i for i, a in enumerate(audio) if _get(a, "default")), 0)

    def _apply_facts(self, media, part_out, facts, part, detail):
        bitrate = _int(facts.get("bitrate"))
        if bitrate:
            media["bitrate"] = bitrate
        if _int(facts.get("size")):
            part_out["size"] = _int(facts["size"])
        video, audio, subs = _streams(facts)
        if video:
            v = video[0]
            width, height = _int(_get(v, "width")), _int(_get(v, "height"))
            if _get(v, "codec"):
                media["videoCodec"] = _codec(_get(v, "codec"))
            if _get(v, "profile"):
                media["videoProfile"] = part_out["videoProfile"] = str(_get(v, "profile")).lower()
            if width and height:
                media["width"], media["height"] = width, height
                media["aspectRatio"] = round(width / height, 2)
                media["videoResolution"] = _resolution(width, height)
            rate = _float(_get(v, "frameRate", "frame_rate", "fps", "r_frame_rate"))
            if rate:
                media["videoFrameRate"] = _rate_label(rate)
        if audio:
            a = audio[self._preferred_audio(audio)]
            if _get(a, "codec"):
                media["audioCodec"] = _codec(_get(a, "codec"))
            if _int(_get(a, "channels")):
                media["audioChannels"] = _int(_get(a, "channels"))
        if not detail:
            return
        out, pid, kind, item_id = [], part["provider_id"], part["kind"], part["item_id"]
        first_audio = self._preferred_audio(audio)
        spoken = self._language_names()
        used = set()   # rendered indices in use: synthesized ones bump past explicit collisions
        for n, v in enumerate(video):
            index = _int(_get(v, "index"), None)
            if index is None or not (0 <= index < 10 ** 9) or index in used:
                index = n
                while index in used:
                    index += 1
            used.add(index)
            codec = _codec(_get(v, "codec") or "")
            s = {"id": stable_id(NS_VIDEO, pid, kind, item_id, index), "streamType": 1, "index": index,
                 "codec": codec, "default": n == 0 or bool(_get(v, "default")),
                 "streamIdentifier": str(index + 1),
                 "displayTitle": _video_title(v, codec), "extendedDisplayTitle": _video_title(v, codec)}
            _copy(s, v, (("width", "width"), ("height", "height"), ("profile", "profile"), ("level", "level"),
                         ("bitDepth", "bit_depth"), ("pixelFormat", "pixel_format"), ("colorSpace", "color_space"),
                         ("colorTrc", "color_trc"), ("colorPrimaries", "color_primaries"), ("bitrate", "bitrate")))
            rate = _float(_get(v, "frameRate", "frame_rate", "fps", "r_frame_rate"))
            if rate:
                s["frameRate"] = round(rate, 3)
            out.append(s)
        for n, a in enumerate(audio):
            index = _int(_get(a, "index"), None)
            if index is None or not (0 <= index < 10 ** 9) or index in used:
                index = len(video) + n
                while index in used:
                    index += 1
            used.add(index)
            codec = _codec(_get(a, "codec") or "")
            title = _audio_title(a, codec)
            s = {"id": stable_id(NS_AUDIO, pid, kind, item_id, index), "streamType": 2, "index": index,
                 "codec": codec, "default": n == first_audio, "selected": n == first_audio,
                 "streamIdentifier": str(index + 1), "displayTitle": title, "extendedDisplayTitle": title}
            _copy(s, a, (("channels", "channels"), ("samplingRate", "sample_rate", "sampling_rate"),
                         ("audioChannelLayout", "channel_layout", "layout"), ("bitrate", "bitrate"),
                         ("profile", "profile"), ("language", "language"), ("languageCode", "language"),
                         ("title", "title")))
            out.append(s)
        for n, t in enumerate(subs):
            index = _int(_get(t, "index"), None)
            if index is None or not (0 <= index < 10 ** 9) or index in used:
                index = len(video) + len(audio) + n
                while index in used:
                    index += 1
            used.add(index)
            codec = _codec(_get(t, "codec") or "")
            title = _get(t, "title") or _language_label(_get(t, "languageCode", "language")) or "Subtitle"
            s = {"id": stable_id(NS_SUB, pid, kind, item_id, index), "streamType": 3, "index": index,
                 "codec": "srt" if codec == "subrip" else codec,
                 # With an Audio language set, another language's subtitles are no default: a file that marks its
                 # German subtitles default would otherwise show them over the English audio.
                 "default": bool(_get(t, "default")) and (not spoken or
                                                          str(_get(t, "languageCode", "language") or "").lower() in spoken),
                 "forced": bool(_get(t, "forced")), "streamIdentifier": str(index + 1),
                 "displayTitle": title, "extendedDisplayTitle": title}
            _copy(s, t, (("language", "language"), ("languageCode", "language"), ("title", "title")))
            out.append(s)
        if out:
            part_out["Stream"] = out

    def _render(self, item, detail=False, sid=None):
        if item.kind == "movie":
            out = self._movie(item, detail, sid)
        elif item.kind == "show":
            out = self._show(item, detail, sid=sid)
        elif item.kind == "season":
            out = self._season(item, sid)
        else:
            out = self._episode(item, detail, sid)
        return _no_missing_pictures(out)

    # -- answers --

    def _section(self, sid):
        return self._current().sections.get(_int(sid, None))

    def sections(self):
        """/library/sections: the two libraries, Movies and TV Shows."""
        now = int(time.time())
        directories = []
        for section in self._current().sections.values():
            kind = section.kind
            # When its contents last changed, not the time of the request: an app that syncs (Infuse) reads a
            # newer time as "something changed" and asks the library again, over and over.
            added = [getattr(item, "added", 0) or 0 for item in section.items]
            changed = max(added) if added else now
            created = min(a for a in added if a) if any(added) else changed
            agent, scanner = (("tv.plex.agents.movie", "Plex Movie") if kind == MOVIE
                              else ("tv.plex.agents.series", "Plex TV Series"))
            directories.append({
                "allowSync": False, "art": "/:/resources/%s-fanart.jpg" % kind, "composite": "",
                "filters": True, "refreshing": False, "thumb": "/:/resources/%s.png" % kind,
                "key": str(section.id), "type": kind, "title": section.title, "agent": agent,
                "scanner": scanner, "language": "en-US", "uuid": section.uuid, "updatedAt": changed,
                "createdAt": created, "scannedAt": changed, "content": True, "directory": True,
                "contentChangedAt": changed,
                "hidden": 0, "Location": [{"id": section.id, "path": "/coax/%s/%s" % (kind, section.id)}]})
        return {"MediaContainer": {"size": len(directories), "allowSync": False, "title1": "Plex Library",
                                   "Directory": directories}}

    def section_list(self):
        """[{id, title, type, count}] for the Settings page."""
        return [{"id": s.id, "title": s.title, "type": s.kind, "count": len(s.items)}
                for s in self._current().sections.values()]

    def section(self, sid):
        """/library/sections/{sid}: the section's own menu (the views older Plex apps list)."""
        section = self._section(sid)
        if section is None:
            return None
        kind = section.kind
        directories = [{"key": "all", "title": "All " + section.title},
                       {"key": "unwatched", "title": "Unwatched"},
                       {"key": "recentlyAdded", "title": "Recently Added"},
                       {"key": "onDeck", "title": "Continue Watching"},
                       {"key": "genre", "secondary": True, "title": "By Genre"},
                       {"key": "year", "secondary": True, "title": "By Year"},
                       {"key": "firstCharacter", "secondary": True, "title": "By First Letter"},
                       {"key": "search?type=%d" % section.number, "prompt": "Search " + section.title,
                        "search": True, "title": "Search..."}]
        return {"MediaContainer": {
            "size": len(directories), "allowSync": False, "art": "/:/resources/%s-fanart.jpg" % kind,
            "content": "secondary", "identifier": IDENTIFIER, "librarySectionID": section.id,
            "librarySectionTitle": section.title, "librarySectionUUID": section.uuid,
            "mediaTagPrefix": TAG_PREFIX, "mediaTagVersion": 1, "nocache": True,
            "thumb": "/:/resources/%s.png" % kind, "title1": section.title, "viewGroup": "secondary",
            "viewMode": 65592, "Directory": directories}}

    def section_all(self, sid, start, size, sort=None, type_=None, filters=None):
        """/library/sections/{sid}/all, paged by X-Plex-Container-Start/Size. Unpaged (both None) lists everything
        with no totalSize or offset, as Plex Media Server does. type 3 (seasons) and 4 (episodes) in a TV library
        list what is known without asking the provider."""
        type_ = _int(type_, 0)
        filters = filters or {}
        section = self._section(sid)
        if section is None:
            return None
        snap = self._current()
        # Plex's types: 1 movie, 2 show, 3 season, 4 episode, 18 collection, ... A type this library does not hold
        # lists nothing (a syncing app asks for collections, type 18, in every library: answering the movies again
        # breaks its index).
        if type_ == 18:
            return self.collections(section.id, start, size)
        if type_ and type_ not in ((1,) if section.kind == MOVIE else (2, 3, 4)):
            return self._container(section.id, [], title1=section.title, title2="All " + section.title,
                                   viewGroup=section.kind, totalSize=0, offset=_int(start, 0) or 0)
        if section.kind == SHOW and type_ in (3, 4):
            items = self._known_leaves(snap, section)[0 if type_ == 3 else 1]
            view = "season" if type_ == 3 else "episode"
        else:
            items = snap.ordered(section.id, sort)
            view = section.kind
            if section.kind == SHOW:
                self._scan(snap)   # every show's episode counts from the disk cache, once per catalog
        items = self._filter(items, filters)
        window, page = _window(items, start, size)
        if view in (MOVIE, SHOW):
            self._want(window)
        rendered = [self._render(item, sid=section.id) for item in window]
        extra = {"title1": section.title, "title2": "All " + section.title, "viewGroup": view,
                 "viewMode": 65592, "art": "/:/resources/%s-fanart.jpg" % section.kind,
                 "thumb": "/:/resources/%s.png" % section.kind, "nocache": True}
        if page:
            extra["totalSize"], extra["offset"] = page
        if str(filters.get("includeMeta") or "") == "1":
            extra["Meta"] = _list_meta(section)
        return self._container(section.id, rendered, **extra)

    def _known_leaves(self, snap, section):
        """([Season], [Episode]) of a section's shows as the cached episode lists know them, in the shows' order. Built
        once per snapshot (a sync pages through them, and each page must not read every list again), and again only
        when a show opened since changed what is known or a provider's episode lists were written to disk."""
        from app.providers import vod as vodcat

        def written(pid):
            try:
                return os.stat(vodcat.cache_path(pid, "-episodes")).st_mtime_ns
            except OSError:
                return None

        with snap.leaves_lock:
            stamp = (self._leaves_stamp, [written(pid) for pid in sorted(snap.per_pid)])
            hit = snap.leaves.get(section.id)
            if hit is not None and hit[0] == stamp:
                snap.leaves_used[section.id] = time.monotonic()
                return hit[1:]
            known, by_pid = {}, {}
            for show in section.items:
                by_pid.setdefault(show.pid, []).append(show)
            for pid, mine in by_pid.items():
                known.update({(pid, sid): eps for sid, eps in self._cached(pid, mine).items()})
            seasons, leaves = [], []
            for show in section.items:
                episodes = known.get((show.pid, show.id))
                for season in episodes.seasons if episodes else ():
                    seasons.append(season)
                    leaves.extend(season.episodes)
            snap.leaves[section.id] = (stamp, seasons, leaves)
            snap.leaves_used[section.id] = time.monotonic()
            self._forget_leaves_later(snap, section.id)
            return seasons, leaves

    def _forget_leaves_later(self, snap, sid):
        """Let a section's episode list go once no sync has paged through it for LEAVES_IDLE seconds, so one full
        TV sync does not hold every known episode in memory until the next catalog."""
        def check():
            with snap.leaves_lock:
                idle = time.monotonic() - snap.leaves_used.get(sid, 0)
                if idle >= LEAVES_IDLE:
                    snap.leaves.pop(sid, None)
                    snap.leaves_used.pop(sid, None)
                    return
            timer = threading.Timer(LEAVES_IDLE - idle + 1, check)
            timer.daemon = True
            timer.start()
        timer = threading.Timer(LEAVES_IDLE + 1, check)
        timer.daemon = True
        timer.start()

    def _filter(self, items, filters):
        genre = str(filters.get("genre") or "").strip()
        year = _int(filters.get("year"), 0)
        decade = _int(filters.get("decade"), 0)
        rating = str(filters.get("contentRating") or "")
        title = _norm(str(filters.get("title") or ""))
        letter = str(filters.get("firstCharacter") or "").strip()
        unwatched = str(filters.get("unwatched") or "") == "1"
        in_progress = str(filters.get("inProgress") or "") == "1"
        guids = {g for g in str(filters.get("guid") or "").split(",") if g}
        # field>>=T and field<<=T (after, before T) and field>=T, field<=T (from, up to T; parsed as "field>" and
        # "field<"), as an app's sync asks, on updatedAt, addedAt, lastViewedAt and viewCount
        bounds = []
        for key, value in filters.items():
            field, op = key.rstrip("<>"), key[len(key.rstrip("<>")):]
            _val = str(value)
            _digits = _val[1:] if _val.startswith("-") else _val
            if field in ("updatedAt", "addedAt", "lastViewedAt", "viewCount") and op in (">>", "<<", ">", "<") \
                    and _digits.isdecimal() and len(_digits) <= 18:
                bounds.append((field, op, int(value)))
        if bounds:
            def value_of(item, field):
                if field == "updatedAt":
                    return self._updated(item)
                if field == "addedAt":
                    return (item.show if item.kind in ("season", "episode") else item).added or 0
                return _int(self._state(item.key).get(field))
            passes = {">>": lambda a, b: a > b, "<<": lambda a, b: a < b, ">": lambda a, b: a >= b,
                      "<": lambda a, b: a <= b}
            items = [i for i in items if all(passes[op](value_of(i, f), v) for f, op, v in bounds)]
        if not (genre or year or decade or rating or title or letter or unwatched or in_progress or guids):
            return items
        viewed = self._viewed_by_show() if unwatched else None
        wanted = {genre.lower()}
        if genre.isdecimal():
            known = self._genre_names.get(int(genre)) if len(genre) <= 19 else None
            wanted.add(known or next((g.lower() for g in self._all_genres(items) if str(genre_id(g)) == genre), genre))
        out = []
        for item in items:
            if genre and not wanted.intersection(g.lower() for g in self._genres(item)):
                continue
            if year and getattr(item, "year", 0) != year:
                continue
            if decade and (getattr(item, "year", 0) or 0) // 10 * 10 != decade:
                continue
            if rating and (self._meta(item) or {}).get("contentRating") != rating:
                continue
            if title and title not in item.sort:
                continue
            if letter and _first_character(item.sort) != letter.upper():
                continue
            if unwatched and item.kind in ("show", "season"):
                leaves, seen = ((self._show_counts(item, viewed)[1:]) if item.kind == "show" else
                                (len(item.episodes), sum(1 for e in item.episodes if self._watched(e.key))))
                if leaves and seen >= leaves:   # a show is watched when every episode is
                    continue
            elif unwatched and self._watched(item.key):
                continue
            if in_progress and _int(self._state(item.key).get("viewOffset")) <= 0:
                continue
            if guids and not guids.intersection(self._guids(item)):
                continue
            out.append(item)
        return out

    def _all_genres(self, items):
        return {g for t in items for g in self._genres(t)}

    # -- genre collections --

    def _genre_counts(self, section):
        """{genre: titles} of a library (with .newest, {genre: its newest title}), worked out at most every
        RANK_EVERY seconds (details keep arriving)."""
        snap = self._current()
        key = (snap.generation, "genres", section.id)
        hit = self._ranks.get(key)
        if hit is not None and time.monotonic() - hit[0] < RANK_EVERY:
            return hit[1]
        counts, newest, spelled = Counter(), {}, {}
        for item in section.items:   # newest first: a genre's first title is its newest, the collection's picture
            for g in self._genres(item):
                name = spelled.setdefault(g.lower(), g)   # "Comedy" and "comedy" are one genre, one id
                counts[name] += 1
                newest.setdefault(name, item)
        counts.newest = newest
        with self._lock:
            self._genre_names.update({genre_id(n): n.lower() for n in counts})
            self._ranks = {k: v for k, v in self._ranks.items() if k[0] == snap.generation}
            self._ranks[key] = (time.monotonic(), counts)
        return counts

    def _collection_entry(self, section, name, count):
        """A genre as a Plex collection (type collection, subtype movie or show) in its library."""
        gid = genre_id(name)
        key = NS_COLLECTION * _SPAN + section.id * 10 ** 7 + gid
        out = {"ratingKey": str(key), "key": "/library/collections/%d/children" % key, "guid": "collection://%d" % key,
               "type": "collection", "title": name, "titleSort": name, "subtype": section.kind,
               "summary": "%s %s" % (name, "movies" if section.kind == MOVIE else "TV shows"),
               "index": gid, "childCount": count, "maxYear": None, "smart": "0", "collectionMode": "-1",
               "collectionSort": "0", "librarySectionID": section.id, "librarySectionTitle": section.title,
               "librarySectionKey": "/library/sections/%d" % section.id, "addedAt": int(section.items[0].added)
               if section.items and getattr(section.items[0], "added", None) else None}
        first = getattr(self._genre_counts(section), "newest", {}).get(name)
        if first is not None:
            shown = self._render(first, sid=section.id)
            for name_ in ("thumb", "art"):
                if shown.get(name_):
                    out[name_] = shown[name_]
        return {k: v for k, v in out.items() if v is not None}

    def collections(self, sid, start=None, size=None):
        """/library/sections/{sid}/collections and /all?type=18: one collection per genre, A to Z, paged."""
        section = self._section(sid)
        if section is None:
            return None
        counts = self._genre_counts(section)
        names = sorted(counts, key=str.lower)
        window, page = _window(names, start, size)
        entries = [self._collection_entry(section, n, counts[n]) for n in window]
        return self._container(section.id, entries, title1=section.title, title2="Collections",
                               viewGroup="collection", **_page_fields(page))

    def collection(self, rating_key, children=False, start=None, size=None):
        """/library/collections/{k} and /library/metadata/{k} (the collection), or their /children (its titles,
        newest first, paged); None for an unknown key."""
        key = _int(rating_key, 0) - NS_COLLECTION * _SPAN
        section = self._section(key // 10 ** 7)
        if section is None:
            return None
        gid = key % 10 ** 7
        counts = self._genre_counts(section)
        name = next((g for g in counts if genre_id(g) == gid), None)
        if name is None:
            return None
        if not children:
            return self._container(section.id, [self._collection_entry(section, name, counts[name])])
        doc = self.section_all(section.id, start, size, sort="addedAt:desc", filters={"genre": str(gid)})
        if doc is not None:
            doc["MediaContainer"].update(title1=section.title, title2=name, key=str(_int(rating_key, 0)))
        return doc

    def genres(self, sid):
        """/library/sections/{sid}/genre: one Directory per genre, keyed by a stable id the /all filter takes."""
        section = self._section(sid)
        if section is None:
            return None
        counts = self._genre_counts(section)
        directories = [{"fastKey": "/library/sections/%d/all?genre=%d" % (section.id, genre_id(g)),
                        "key": str(genre_id(g)), "title": g, "type": "genre", "size": counts[g]}
                       for g in sorted(counts, key=str.lower)]
        return {"MediaContainer": {"size": len(directories), "allowSync": False, "identifier": IDENTIFIER,
                                   "librarySectionID": section.id, "title1": section.title, "title2": "By Genre",
                                   "mediaTagPrefix": TAG_PREFIX, "mediaTagVersion": 1, "viewGroup": "secondary",
                                   "Directory": directories}}

    def years(self, sid):
        """/library/sections/{sid}/year: one Directory per release year, newest first, for the /all year filter."""
        section = self._section(sid)
        if section is None:
            return None
        counts = {}
        for item in section.items:
            if item.year:
                counts[item.year] = counts.get(item.year, 0) + 1
        directories = [{"fastKey": "/library/sections/%d/all?year=%d" % (section.id, y), "key": str(y),
                        "title": str(y), "type": "year", "size": counts[y]} for y in sorted(counts, reverse=True)]
        return {"MediaContainer": {"size": len(directories), "allowSync": False, "identifier": IDENTIFIER,
                                   "librarySectionID": section.id, "title1": section.title, "title2": "By Year",
                                   "mediaTagPrefix": TAG_PREFIX, "mediaTagVersion": 1, "viewGroup": "secondary",
                                   "Directory": directories}}

    def first_characters(self, sid):
        """/library/sections/{sid}/firstCharacter: the A to Z jump bar's letters and how many titles start with each,
        in titleSort order ('#' for digits and symbols)."""
        section = self._section(sid)
        if section is None:
            return None
        counts = OrderedDict()
        for item in self._current().ordered(section.id, "titleSort"):
            letter = _first_character(item.sort)
            counts[letter] = counts.get(letter, 0) + 1
        directories = [{"size": n, "key": c, "title": c} for c, n in counts.items()]
        return {"MediaContainer": {"size": len(directories), "allowSync": False, "identifier": IDENTIFIER,
                                   "librarySectionID": section.id, "title1": section.title,
                                   "mediaTagPrefix": TAG_PREFIX, "mediaTagVersion": 1, "Directory": directories}}

    def directories(self, sid, index):
        """/library/sections/{sid}/decade, contentRating, collection, location, sorts and filters: Directory lists
        as Plex gives them. coax has no collections, so that list is empty."""
        section = self._section(sid)
        if section is None:
            return None
        base = "/library/sections/%d" % section.id
        directories, counts = [], {}
        if index == "decade":
            for item in section.items:
                if item.year:
                    counts[item.year // 10 * 10] = counts.get(item.year // 10 * 10, 0) + 1
            directories = [{"fastKey": base + "/all?decade=%d" % d, "key": str(d), "title": "%ds" % d,
                            "type": "decade", "size": counts[d]} for d in sorted(counts, reverse=True)]
        elif index == "contentRating":
            for item in section.items:
                rating = (self._meta(item) or {}).get("contentRating")
                if rating:
                    counts[rating] = counts.get(rating, 0) + 1
            directories = [{"fastKey": base + "/all?contentRating=%s" % urllib.parse.quote(_XML_BAD.sub("", str(r))), "key": r,
                            "title": r, "type": "contentRating", "size": counts[r]} for r in sorted(counts)]
        elif index == "location":
            directories = [{"key": base + "/all", "title": section.title}]
        elif index in ("sorts", "filters"):
            meta = _list_meta(section)["Type"][0]
            if index == "sorts":
                directories = [dict(s, type="sort") for s in meta["Sort"]]
            else:
                directories = [dict(f, key=f["key"] if f["key"].startswith("/") else base + "/" + f["key"])
                               for f in meta["Filter"]]
        return {"MediaContainer": {"size": len(directories), "allowSync": False, "identifier": IDENTIFIER,
                                   "librarySectionID": section.id, "title1": section.title,
                                   "mediaTagPrefix": TAG_PREFIX, "mediaTagVersion": 1, "viewGroup": "secondary",
                                   "Directory": directories}}

    def metadata(self, rating_key, children=False, start=None, size=None):
        """/library/metadata/{k} and /library/metadata/{k}/children (paged by start and size), or None for an
        unknown key. A show's children may ask the provider for that one show's episode list; nothing else does."""
        if _int(rating_key, 0) // _SPAN == NS_COLLECTION:
            return self.collection(rating_key, children, start, size)
        item = self._lookup(rating_key)
        if item is None:
            return None
        self._want([item])
        sid = self._section_of(item)
        if not children:
            if item.kind == "show":
                return self._container(sid, [self._show(item, True)])
            return self._container(sid, [self._render(item, detail=True)])
        if item.kind == "show":
            episodes = self.episodes(item, fetch=True)
            window, page = _window(episodes.seasons, start, size)
            seasons = [self._season(s) for s in window]
            key = str(item.key)
            thumb, art = self._names(item)
            section = self._section(sid)
            return self._container(sid, seasons, key=key, title1=section.title if section else None,
                                   title2=item.title, parentTitle=item.title, parentYear=item.year or None,
                                   parentIndex=1, parentRatingKey=key, summary=item.plot,
                                   thumb=self._image(key, thumb), art=self._image(key, art), viewGroup="season",
                                   viewMode=65593, nocache=True, leafCount=episodes.leaves,
                                   **_page_fields(page))
        if item.kind == "season":
            show = item.show
            thumb, art = self._names(show)
            window, page = _window(item.episodes, start, size)
            rendered = [self._episode(e) for e in window]
            return self._container(sid, rendered, key=str(item.key), title1=show.title, title2=item.title,
                                   parentIndex=item.number, parentTitle=item.title, parentRatingKey=str(item.key),
                                   grandparentRatingKey=show.key, grandparentTitle=show.title,
                                   thumb=self._image(item.key, thumb), art=self._image(show.key, art),
                                   viewGroup="episode", viewMode=65592, nocache=True, **_page_fields(page))
        return self._container(sid, [])

    def grandchildren(self, rating_key, start, size):
        """/library/metadata/{k}/allLeaves: every episode of a show (or of a season), paged."""
        item = self._lookup(rating_key)
        if item is None or item.kind not in ("show", "season"):
            return None
        show = item if item.kind == "show" else item.show
        if item.kind == "show":
            leaves = [e for s in self.episodes(item, fetch=True).seasons for e in s.episodes]
        else:
            leaves = list(item.episodes)
        window, page = _window(leaves, start, size)
        thumb, art = self._names(show)
        extra = {"key": str(item.key), "title1": show.title, "title2": "All episodes", "viewGroup": "episode",
                 "viewMode": 65592, "grandparentRatingKey": show.key, "grandparentTitle": show.title,
                 "thumb": self._image(show.key, thumb), "art": self._image(show.key, art), "nocache": True}
        if page:
            extra["totalSize"], extra["offset"] = page
        return self._container(self._section_of(show), [self._episode(e) for e in window], **extra)

    # -- search --

    def _matches(self, query, kinds=("movie", "show", "episode"), pool=None):
        """[(rank, item)]: 0 the whole title, 1 the title's start, 2 a word's start, 3 every word somewhere. Case,
        accents and a leading article never matter; episodes are searched among those in memory only. `pool`
        limits the search to one library's titles."""
        q = _norm(query)
        words = q.split()
        if not words:
            return []
        snap = self._current()
        pools = []
        if pool is not None:
            pools.append(pool)
        else:
            if "movie" in kinds:
                pools.append(snap.movies)
            if "show" in kinds:
                pools.append(snap.shows)
            if "episode" in kinds:
                with self._lock:
                    held = list(self._episodes.items())
                # Only episodes of shows in the current snapshot: a fetch started before
                # VOD was switched off (live-only snapshot) must not repopulate search.
                live_shows = {(s.pid, s.id) for s in snap.shows}
                pools.append([e for key, h in held if key in live_shows
                              for s in h.seasons for e in s.episodes])
        out = []
        for items in pools:
            for item in items:
                hay = getattr(item, "hay", None) or item.sort
                if not all(w in hay for w in words):
                    continue
                if item.sort == q:
                    rank = 0
                elif item.sort.startswith(q):
                    rank = 1
                elif all((" " + w) in (" " + hay) for w in words):
                    rank = 2
                else:
                    rank = 3
                out.append((rank, item))
        out.sort(key=lambda r: (r[0], r[1].sort, r[1].key))
        return out

    def search(self, query, limit=20):
        """/hubs/search: one hub each for movies, shows and episodes across every library, best matches first."""
        limit = max(0, min(_int(limit, 20), 100))
        found = self._matches(query)
        hubs = []
        for kind, title in (("movie", "Movies"), ("show", "Shows"), ("episode", "Episodes")):
            mine = [(rank, item) for rank, item in found if item.kind == kind]
            items = []
            for rank, item in mine[:limit]:
                rendered = self._render(item)
                rendered["score"] = "%.5f" % (0.99 - 0.1 * rank)
                items.append(rendered)
            hub = {"title": title, "type": kind, "hubIdentifier": kind, "context": "", "size": len(items),
                   "more": len(mine) > len(items), "style": "shelf"}
            if items:
                hub["Metadata"] = items
            hubs.append(hub)
        return {"MediaContainer": {"size": len(hubs), "Hub": hubs}}

    def flat_search(self, query, start=0, size=20):
        """/search: Plex Media Server's older search, one flat Metadata list across every library, as it answers:
        the best SEARCH_PER_TYPE movies, then shows, then episodes (Plozz and Rivulet read this one, not the hubs).
        A list of hundreds, which Plex never sends, left apps unable to scroll to its end."""
        found = [item for _rank, item in self._matches(query)]
        found = [item for kind in ("movie", "show", "episode")
                 for item in [i for i in found if i.kind == kind][:SEARCH_PER_TYPE]]
        window, page = _window(found, start, size)
        rendered = [self._render(item) for item in window]
        box = {"size": len(rendered), "allowSync": False, "identifier": IDENTIFIER, "mediaTagPrefix": TAG_PREFIX,
               "mediaTagVersion": 1, "title1": "Search for '%s'" % (query or "")}
        if page:
            box["totalSize"], box["offset"] = page
        box["Metadata"] = rendered
        return {"MediaContainer": box}

    def section_search(self, sid, query, start=None, size=None):
        """/library/sections/{sid}/search?query=: the library's matching titles, paged like /all."""
        section = self._section(sid)
        if section is None:
            return None
        items = [item for _rank, item in self._matches(query, pool=section.items)]
        window, page = _window(items, start, size)
        extra = {"title1": section.title, "title2": "Search for '%s'" % (query or ""), "viewGroup": section.kind,
                 "viewMode": 65592}
        if page:
            extra["totalSize"], extra["offset"] = page
        return self._container(section.id, [self._render(i, sid=section.id) for i in window], **extra)

    def universal_search(self, query, start=None, size=None):
        """/library/search: SearchResult entries (score and one Metadata each), the newer Plex apps' search."""
        found = self._matches(query, ("movie", "show"))
        window, page = _window(found, start, size)
        results = [{"score": round(0.99 - 0.1 * rank, 2), "Metadata": self._render(item)} for rank, item in window]
        out = {"size": len(results), "SearchResult": results}
        if page:
            out["totalSize"], out["offset"] = page
        return {"MediaContainer": out}

    # -- hubs --

    def continue_watching(self, section_id=None, limit=HUB_SIZE):
        """Titles with a resume point, last watched first: of one library, or movies and episodes of all."""
        if self.view_state is None or not hasattr(self.view_state, "items"):
            return []
        section = self._section(section_id) if section_id is not None else None
        if section_id is not None and section is None:
            return []
        try:
            states = self.view_state.items()
            states = list(states.items() if isinstance(states, dict) else states)
        except Exception as exc:
            log.warning("Plex library: view state not listed: %s", exc)
            return []
        wanted = ("movie", "episode") if section is None else (("movie",) if section.kind == MOVIE else ("episode",))
        rows = []
        for key, state in states:
            state = state or {}
            offset = _int(state.get("viewOffset"))
            if offset <= 0:
                continue
            item = self._lookup(key)
            if item is None or item.kind not in wanted or str(item.key) != str(key):
                continue   # a version's old key: its movie shows the state kept under its own key
            title = item.show if item.kind == "episode" else item
            if section is not None and section.id not in title.sections:
                continue
            rows.append((_int(state.get("lastViewedAt")), item))
        rows.sort(key=lambda r: -r[0])
        sid = section.id if section is not None else None
        return [self._render(item, sid=sid) for _when, item in rows[:limit]]

    def _recent_hub(self, target):
        """Recently added: every movie or show (target MOVIE or SHOW, the home screen) or one library (a Section)."""
        snap = self._current()
        if isinstance(target, Section):
            items, kind = snap.ordered(target.id, "addedAt:desc"), target.kind
            ident = ("movie.recentlyadded.%d" if kind == MOVIE else "tv.recentlyadded.%d") % target.id
            context = "hub.movie.recentlyadded" if kind == MOVIE else "hub.tv.recentlyadded"
            title = "Recently Added in " + target.title
            key = "/library/sections/%d/all?type=%d&sort=addedAt:desc" % (target.id, target.number)
            sid = target.id
        else:
            items, kind, sid = snap.ordered(target, "addedAt:desc"), target, None
            ident, context, title = (("home.movies.recent", "hub.home.movies.recent", "Recently Added Movies")
                                     if kind == MOVIE else ("home.television.recent", "hub.home.television.recent",
                                                            "Recently Added TV"))
            key = "/hubs/home/recentlyAdded?type=%d" % (1 if kind == MOVIE else 2)
        shown = items[:HUB_SIZE]
        self._want(shown)
        rendered = [self._render(i, sid=sid) for i in shown]
        hub = {"context": context, "hubIdentifier": ident, "key": key, "type": kind, "title": title,
               "size": len(rendered), "more": len(items) > len(rendered), "promoted": True, "style": "shelf"}
        if rendered:
            hub["Metadata"] = rendered
        return hub

    def _rating(self, item):
        """A title's score for Top Rated: critics' and audience ratings averaged. Both are asked for, as a title
        rated by a handful of viewers alone (a perfect 10) is no recommendation. Adult titles are left out."""
        meta = self._meta(item) or {}
        critics, audience = _float(meta.get("rating")) or 0.0, _float(meta.get("audienceRating")) or 0.0
        if not critics or not audience or "adult" in (g.lower() for g in self._genres(item)):
            return 0.0
        return (critics + audience) / 2

    def _released(self, section):
        """A library's titles with a known release date up to today, newest first (adult titles left out)."""
        today = time.strftime("%Y-%m-%d")
        dated = []
        for t in section.items:
            meta = self._meta(t) or {}
            when = meta.get("originallyAvailableAt") or ""
            if not isinstance(when, str):
                continue
            if when and when <= today and "adult" not in (g.lower() for g in self._genres(t)):
                dated.append((when, t))
        dated.sort(key=lambda wt: wt[0], reverse=True)
        return [t for _w, t in dated]

    def _ranked(self, section):
        """A library's titles by rating (Plex's details), best first, and by release date, newest first, worked out
        at most every RANK_EVERY seconds:
        details arrive in the background, and 100,000 titles take a moment to rank."""
        snap = self._current()
        key = (snap.generation, section.id)
        hit = self._ranks.get(key)
        if hit is not None and time.monotonic() - hit[0] < RANK_EVERY:
            return hit[1]
        rated = [(r, t) for t in section.items for r in (self._rating(t),) if r > 0]
        rated.sort(key=lambda rt: -rt[0])
        ranked = ([t for _r, t in rated], self._released(section))
        with self._lock:
            self._ranks = {k: v for k, v in self._ranks.items() if k[0] == snap.generation}
            self._ranks[key] = (time.monotonic(), ranked)
        return ranked

    def _ranked_hub(self, section, which):
        """Recommended rows of a library, as Plex Media Server shows them: Recently Released (newest release
        first), Top Rated, and Top Unwatched (top rated, not watched yet)."""
        kind = section.kind
        noun = "Movies" if kind == MOVIE else "Shows"
        if which == "released":
            items, title = self._ranked(section)[1], "Recently Released " + noun
        elif which == "top":
            items, title = self._ranked(section)[0], "Top Rated " + noun
        else:
            items, title = [t for t in self._ranked(section)[0][:HUB_SIZE * 20] if not self._watched(t.key)], \
                "Top Unwatched " + noun
        shown = items[:HUB_SIZE]
        if not shown:
            return None
        self._want(shown)
        rendered = [self._render(i, sid=section.id) for i in shown]
        ident = "%s.%s.%d" % ("movie" if kind == MOVIE else "tv", which, section.id)
        return {"context": "hub.%s.%s" % ("movie" if kind == MOVIE else "tv", which), "hubIdentifier": ident,
                "key": "/hubs/sections/%d/%s" % (section.id, which), "type": kind, "title": title,
                "size": len(rendered), "more": False, "style": "shelf", "Metadata": rendered}

    def ranked_hub_container(self, section_id, which):
        """/hubs/sections/{id}/{released|top|unwatched}: one recommended row's own list."""
        section = self._section(section_id)
        if section is None:
            return None
        hub = self._ranked_hub(section, which)
        return self._container(section.id, hub["Metadata"] if hub else [], title1=hub["title"] if hub else "")

    def recently_added(self, type_, start=None, size=None):
        """/hubs/home/recentlyAdded?type=1|2: the home hub's own list, every library's newest first, paged."""
        kind = MOVIE if _int(type_, 1) == 1 else SHOW
        items = self._current().ordered(kind, "addedAt:desc")
        window, page = _window(items, start, size)
        self._want(window)
        extra = {"title1": "Recently Added Movies" if kind == MOVIE else "Recently Added TV",
                 "viewGroup": kind, "viewMode": 65592, "nocache": True}
        if page:
            extra["totalSize"], extra["offset"] = page
        return self._container(None, [self._render(i) for i in window], **extra)

    def recently_added_all(self, movies, shows, start=None, size=None):
        """/library/recentlyAdded: movies and shows of every library merged newest first, paged (50 unpaged)."""
        snap = self._current()
        lists = ([snap.ordered(MOVIE, "addedAt:desc")] if movies else []) + \
                ([snap.ordered(SHOW, "addedAt:desc")] if shows else [])
        total = sum(len(items) for items in lists)
        first = max(_int(start, 0), 0)
        count = max(_int(size, 50) if size not in (None, "") else 50, 0)
        merged = heapq.merge(*lists, key=lambda t: (t.added, t.sort, t.key), reverse=True)
        window = list(itertools.islice(merged, first, first + count))
        self._want(window)
        return self._container(None, [self._render(i) for i in window], title1="Recently Added", viewMode=65592,
                               nocache=True, totalSize=total, offset=min(first, total))

    def all_titles(self, type_, start, size, sort=None, filters=None):
        """/library/all?type=1|2: every library's movies or shows (each title once), filters applied, paged."""
        kind = {1: MOVIE, 2: SHOW}.get(_int(type_, 0))
        if kind is None:
            return self._container(None, [])
        items = self._filter(self._current().ordered(kind, sort), filters or {})
        window, page = _window(items, start, size)
        self._want(window)
        extra = {"viewGroup": kind, "viewMode": 65592, "nocache": True}
        if page:
            extra["totalSize"], extra["offset"] = page
        return self._container(None, [self._render(i) for i in window], **extra)

    def _continue_hub(self, section):
        items = self.continue_watching(section.id if section is not None else None)
        if section is None:
            hub = {"context": "hub.home.continue", "hubIdentifier": "home.continue", "type": "mixed",
                   "key": "/hubs/home/continueWatching", "style": "hero", "promoted": True}
        elif section.kind == MOVIE:
            hub = {"context": "hub.movie.inprogress", "hubIdentifier": "movie.inprogress.%d" % section.id,
                   "type": "movie", "key": "/hubs/sections/%d/continueWatching/items" % section.id, "style": "shelf"}
        else:
            hub = {"context": "hub.tv.inprogress", "hubIdentifier": "tv.inprogress.%d" % section.id,
                   "type": "episode", "key": "/hubs/sections/%d/continueWatching/items" % section.id,
                   "style": "shelf"}
        hub.update(title="Continue Watching", size=len(items), more=False)
        if items:
            hub["Metadata"] = items
        return hub

    def hubs(self, section_id=None):
        """/hubs (home: Continue Watching, recently added movies and shows across every library) or
        /hubs/sections/{id}."""
        if section_id is None or _int(section_id, 0) == 0:
            hubs = [self._continue_hub(None), self._recent_hub(MOVIE), self._recent_hub(SHOW)]
            return {"MediaContainer": {"size": len(hubs), "allowSync": False, "identifier": IDENTIFIER, "Hub": hubs}}
        section = self._section(section_id)
        if section is None:
            return None
        hubs = [self._continue_hub(section), self._recent_hub(section)] + [
            h for h in (self._ranked_hub(section, which) for which in ("released", "top", "unwatched")) if h]
        return {"MediaContainer": {"size": len(hubs), "allowSync": False, "identifier": IDENTIFIER,
                                   "librarySectionID": section.id, "librarySectionTitle": section.title,
                                   "librarySectionUUID": section.uuid, "Hub": hubs}}

    def continue_watching_container(self, section_id=None, start=None, size=None):
        """The Continue Watching hub's own key (/hubs/home/continueWatching and the section forms): 50 unpaged,
        else the page asked for with totalSize."""
        sid = _int(section_id, 0) or None
        if start is None and size is None:
            return self._container(sid, self.continue_watching(sid, limit=50), title1="Continue Watching")
        items = self.continue_watching(sid, limit=None)
        window, page = _window(items, start, size)
        return self._container(sid, window, title1="Continue Watching", **_page_fields(page))

    # -- playback and images --

    def part(self, part_id):
        """What a Part plays: {"id", "provider_id", "kind": "m"|"e", "item_id", "ext", "title", "url"}, or None.
        The url is coax's own /vod address, so a play holds a line slot like any other."""
        item = self._lookup(part_id)
        if item is None or item.kind not in ("movie", "episode"):
            return None
        if item.kind == "movie":
            part_id = _int(part_id, None)
            version = item if item.part == part_id or part_id // _SPAN == NS_PART else None
            # (a left-out copy's part, from an app's cached answer: the title's file plays)
            return self._part_info(item, version) if version is not None else None
        return self._part_info(item) if item.part == _int(part_id, None) else None

    def _part_info(self, item, version=None):
        """A movie's file (its own copy's, or the version named) or an episode's."""
        rating_key = str(item.key)   # the title's, whichever version plays (view state is kept per title)
        if item.kind == "movie":
            pid, kind, title = item.pid, "m", "%s (%d)" % (item.title, item.year) if item.year else item.title
            item = version or item
        else:
            pid, kind = item.show.pid, "e"
            title = "%s S%02dE%02d" % (item.show.title, item.season.number, item.number)
        base = ""
        try:
            base = (self.base_url_fn() or "").rstrip("/")
        except Exception as exc:
            log.warning("Plex library: Base URL not read: %s", exc)
        return {"id": item.part, "provider_id": pid, "kind": kind, "item_id": item.id, "ext": item.ext,
                "title": title, "url": "%s/vod/%s/%s/%s.%s" % (base, pid, kind, item.id, item.ext),
                "rating_key": rating_key}

    def image_url(self, key, which="thumb"):
        """The picture behind /photo/coax/<which>/<key>, or None: Plex's poster and backdrop when the details
        worker found them, else the provider's. "thumb" and "poster" are the poster, "art" and "backdrop" the
        backdrop (the names differ only so apps fetch again once Plex's pictures arrive)."""
        item = self._lookup(key)
        if item is None:
            return None
        art = which in ("art", "backdrop")
        title = item.show if item.kind in ("season", "episode") else item
        meta = self._meta(title) or {}
        poster = meta.get("thumb") or title.logo
        backdrop = meta.get("art") or title.backdrop or poster
        if item.kind == "episode" and not art and item.image:
            return item.image
        if item.kind == "episode" and not art:
            return backdrop or None   # an episode's own picture is a still: the show's backdrop is closest
        return (backdrop if art else poster) or None


# -- helpers --------------------------------------------------------------------------------------------------------

_PICTURES = ("thumb", "art", "parentThumb", "grandparentThumb", "grandparentArt", "banner", "theme")


def _no_missing_pictures(out):
    """Leave out the picture fields of a title that has no such picture (an address that would answer 404)."""
    if isinstance(out, dict):
        for name in _PICTURES:
            if name in out and out[name] is None:
                del out[name]
    return out

def _label(media, tier):
    """Mark a movie's Media with its version: a title (HD, 4K, 4K Dolby Vision), the resolution until the file has
    been read, and Plex's Dolby Vision flag on the video stream."""
    media["title"] = TIER_TITLES.get(tier, tier)
    media.setdefault("videoResolution", "1080" if tier == "hd" else "4k")
    if tier == "dv":
        media["DOVIPresent"] = True
        for stream in (media.get("Part") or [{}])[0].get("Stream") or []:
            if stream.get("streamType") == 1:
                stream.setdefault("DOVIPresent", True)


GENRE_NAMES = {g.lower(): g for g in ('Action', 'Adventure', 'Animation', 'Comedy', 'Crime', 'Documentary', 'Drama', 'Family', 'Fantasy', 'History', 'Horror', 'Music', 'Mystery', 'Romance', 'Science Fiction', 'Thriller', 'War', 'Western', 'TV Movie', 'Kids', 'Reality', 'Talk', 'News', 'Soap', 'Sci-Fi & Fantasy', 'Action & Adventure', 'War & Politics', 'Biography', 'Sport', 'Musical', 'Anime', 'Cartoons')}


def _genre_tag(name):
    """A title's genre as Plex Media Server lists it: its id, the filter that lists the genre's titles, and the name.
    Apps such as Infuse build genre rows and filters from the id and filter."""
    gid = genre_id(name)
    return {"id": gid, "filter": "genre=%d" % gid, "tag": name}


def genre_id(name):
    """A genre's stable id for the genre filter (Plex apps send the id, not the name)."""
    return int.from_bytes(hashlib.sha1(name.lower().encode("utf-8", "surrogatepass")).digest()[:4], "big") % 900000 + 100000


def _first_character(sort):
    first = (sort or "#")[:1].upper()
    return first if "A" <= first <= "Z" else "#"


def _window(items, start, size):
    """A page of a list and (totalSize, offset), or the whole list and None when no paging was asked for. A value
    that is not a whole number (or is negative) means no paging, as WonkVOD found Plex apps expect."""
    if (start is None or start == "") and (size is None or size == ""):
        return items, None
    try:
        first = int(start) if start not in (None, "") else 0
        count = int(size) if size not in (None, "") else None
    except (TypeError, ValueError):
        return items, None
    if first < 0 or (count is not None and count < 0):
        return items, None
    total = len(items)
    first = min(first, total)
    last = total if count is None else min(total, first + count)
    return items[first:last], (total, first)


def _page_fields(page):
    """totalSize and offset for a paged answer (page from _window), nothing for an unpaged one."""
    return {"totalSize": page[0], "offset": page[1]} if page else {}


def _tag_id(name):
    """A stable id for a person's tag (Role, Director), as PMS gives each one."""
    return int.from_bytes(hashlib.sha1(name.lower().encode("utf-8", "surrogatepass")).digest()[:4], "big") % 9000000 + 1000000


def _list_meta(section):
    """The sort and filter choices Plex apps show for a section (includeMeta=1)."""
    kind, number = section.kind, section.number
    base = "/library/sections/%d" % section.id
    sorts = [{"default": "asc", "defaultDirection": "asc", "descKey": "titleSort:desc",
              "firstCharacterKey": base + "/firstCharacter", "key": "titleSort", "title": "Title"},
             {"defaultDirection": "desc", "descKey": "addedAt:desc", "key": "addedAt", "title": "Date Added"},
             {"defaultDirection": "desc", "descKey": "year:desc", "key": "year", "title": "Year"}]
    return {"Type": [{"key": "%s/all?type=%d" % (base, number), "type": kind,
                      "title": "Movies" if kind == MOVIE else "TV Shows", "active": True,
                      "Filter": [{"filter": "genre", "filterType": "string", "key": base + "/genre", "title": "Genre",
                                  "type": "filter"},
                                 {"filter": "unwatched", "filterType": "boolean", "key": "unwatched",
                                  "title": "Unwatched", "type": "filter"}],
                      "Sort": sorts}]}


def _get(d, *names):
    for name in names:
        if isinstance(d, dict) and d.get(name) not in (None, ""):
            return d[name]
    return None


def _float(value):
    # finite-checked below: inf/nan would emit invalid JSON tokens (Infinity/NaN)
    try:
        if isinstance(value, str) and "/" in value:   # ffprobe's "30000/1001"
            num, _, den = value.partition("/")
            got = float(num) / float(den) if float(den) else 0.0
        else:
            got = float(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return got if math.isfinite(got) else 0.0


def _streams(facts):
    def _dicts(values):
        return [s for s in values if isinstance(s, dict)] if isinstance(values, list) else []
    video = _dicts(facts.get("video"))
    audio = _dicts(facts.get("audio"))
    subs = _dicts(facts.get("subtitles") or facts.get("subtitle"))
    for s in _dicts(facts.get("streams")):
        # the server's prober stores Plex's own shape (streamType 1/2/3); ffprobe's shape uses codec_type
        kind = {1: "video", 2: "audio", 3: "subtitle"}.get(_int(s.get("streamType")), "") or \
            str(s.get("type") or s.get("codec_type") or "").lower()
        (video if kind == "video" else audio if kind == "audio" else subs if kind.startswith("sub") else []).append(s)
    return video, audio, subs


def _copy(out, src, pairs):
    for pair in pairs:
        value = _get(src, *pair)   # the Plex name itself first (the prober stores Plex's shape), then ffprobe's
        if value is None:
            continue
        if pair[0] in ("width", "height", "bitDepth", "bitrate", "channels", "samplingRate"):
            value = _int(value)
            if not value:
                continue
        elif pair[0] == "level":
            value = _int(value)
        out[pair[0]] = value


_CODECS = {"h264": "h264", "avc": "h264", "avc1": "h264", "hevc": "hevc", "h265": "hevc", "mpeg2video": "mpeg2video",
           "ac-3": "ac3", "eac3": "eac3", "e-ac-3": "eac3", "dca": "dca", "dts": "dca", "subrip": "srt"}


def _codec(value):
    value = str(value or "").lower()
    return _CODECS.get(value, value)


def _resolution(width, height):
    if width >= 3200 or height >= 1800:
        return "4k"
    if width >= 1700 or height >= 1000:
        return "1080"
    if width >= 1100 or height >= 700:
        return "720"
    if height >= 540:
        return "576"
    if height >= 450:
        return "480"
    return "sd"


def _rate_label(rate):
    if 23 < rate < 25:
        return "24p"
    if 29 < rate < 31:
        return "NTSC"
    if 24.5 < rate < 25.5:
        return "PAL"
    if 49 < rate < 51:
        return "50p"
    if 59 < rate < 61:
        return "60p"
    return "%.3f" % rate


def _video_title(v, codec):
    height = _int(_get(v, "height"))
    label = {"h264": "H.264", "hevc": "HEVC", "mpeg2video": "MPEG-2", "av1": "AV1", "vp9": "VP9"}.get(codec,
                                                                                                    codec.upper())
    return "%dp (%s)" % (height, label) if height else label or "Video"


def _language_label(code):
    """A language code's name for a track label ("ger" -> "German"), the code itself if unknown, "" for none."""
    code = str(code or "").strip().lower()
    if not code or code == "und":
        return ""
    from app import config as configmod
    for entry in configmod.languages()["languages"]:
        if code == entry["code"] or code in entry.get("aliases", ()):
            return entry["name"]
    return code.upper()


def _audio_title(a, codec):
    channels = _int(_get(a, "channels"))
    layout = {1: "Mono", 2: "Stereo", 6: "5.1", 8: "7.1"}.get(channels, "%d ch" % channels if channels else "")
    label = {"aac": "AAC", "ac3": "Dolby Digital", "eac3": "Dolby Digital+", "dca": "DTS", "mp3": "MP3",
             "truehd": "TrueHD", "flac": "FLAC", "opus": "Opus"}.get(codec, codec.upper())
    language = _get(a, "title") or _language_label(_get(a, "languageCode", "language"))
    parts = " ".join(p for p in (label, layout) if p)
    return "%s (%s)" % (language, parts) if language and parts else (parts or language or "Audio")


# -- XML ------------------------------------------------------------------------------------------------------------

_VIDEO_TYPES = {"movie", "episode", "clip", "trailer"}


def to_xml(container):
    """The same answer as PMS XML: scalars become attributes, lists and dicts child elements named by their key.
    Metadata entries are <Video> for something playable and <Directory> for a show or season, as PMS writes them."""
    root_name, body = next(iter(container.items())) if len(container) == 1 else ("MediaContainer", container)
    root = _element(root_name, body)
    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(root, encoding="utf-8", xml_declaration=False)


def _element(name, data):
    if name == "Metadata" and isinstance(data, dict):
        name = "Video" if data.get("type") in _VIDEO_TYPES else "Directory"
    node = ET.Element(name)
    for key, value in (data or {}).items():
        if value is None:
            continue
        if isinstance(value, list):
            for entry in value:
                if isinstance(entry, dict):
                    node.append(_element(key, entry))
        elif isinstance(value, dict):
            node.append(_element(key, value))
        else:
            node.set(key, _attr(value))
    return node


def _attr(value):
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, float):
        return ("%.3f" % value).rstrip("0").rstrip(".")
    return _XML_BAD.sub("", str(value))
