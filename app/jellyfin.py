"""Video on demand in Jellyfin: the provider's movies and series as .strm files in a folder Jellyfin reads.

Jellyfin plays a ".strm" file (a text file holding one video address) as a regular library item, and it looks every
title up itself (its own TMDB and TVDB access), so coax only writes the files and manages the libraries:

  <folder>/Movies/<Title (Year)>/<Title (Year)>.strm, a 4K or Dolby Vision copy in <Title (Year)> [4K]/...
  <folder>/Movies/<Title (Year)>/<Title (Year)> - 4K.strm
  <folder>/Movies/<Title (Year)>/<Title (Year)> - 4K Dolby Vision.strm
  <folder>/TV Shows/<Show (Year)>/Season 01/<Show (Year)> - S01E02.strm

Two folders, and two Jellyfin libraries (Movies and TV Shows), hold every title chosen for Jellyfin (by a group's Add
all switch, or a hand-pick) of every provider. The HD, 4K and 4K Dolby Vision copies of a movie share one folder,
each file named by its quality, which Jellyfin (and Emby) offer as versions of one title. A copy in another language
than most of the provider's copies carry is a title of its own ("<Title (Year)> - FR"); a copy with no language tag
is in that main language. A show is one copy: the HD one if there is one, else 4K, else Dolby
Vision. Another provider's movie of the same name is one more version of it; its show of the same name is left out
(the episode files would collide). Each file holds coax's own address (<Base URL>/vod/<provider>/<m|e>/<id>.<ext>), never the provider's: the
login stays out of Jellyfin, and every play goes through coax, which holds a line slot for it (app/vodproxy.py).

`folder` is where coax writes (mounted into coax); `jellyfin_folder` is the same folder as Jellyfin sees it, which is
what its libraries point at. Libraries are made through Jellyfin's API with the API key from Settings (POST
/Library/VirtualFolders), with chapter images and trickplay off: both make Jellyfin read every video through, and
each read would hold a provider line for the length of the movie. coax only ever removes what it made: the folders and
libraries it keeps in <data>/cache/jellyfin-state.json (Movies and TV Shows, and the folder and library per group that
coax made before them, which go once the two are written), and only libraries whose every path is under
jellyfin_folder (or is the path coax gave it). Inside its folders it removes only .strm files, and never one of a
provider whose list of that kind is not read in this sync (switched off, or its movie or series list missing or
empty); another provider never overwrites such a file. A jellyfin_folder that is empty or "/" is refused: every path
on the server would count as inside it. A folder keeps the name it was given; when jellyfin_folder changes, its
library moves to the new path and keeps its watch history.

A sync runs on Save, Add all, Sync now, a provider refresh and when a provider's movie and series list changes, in
its own thread. Episode lists are read the way the Channels DVR sync reads them (app/providers/vod.py episodes_for,
the same cache): a budget of calls per sync, and none while the Channels DVR sync of that provider is reading, so the
panel never gets two readers at once. After changes, Jellyfin is asked to scan (POST /Library/Refresh), at most every
few minutes.
"""

import collections
import itertools
import json
import logging
import math
import os
import posixpath
import re
import threading
import time
import uuid
from urllib.parse import urlsplit

from app import vod as vodlib

log = logging.getLogger("coax.jellyfin")

TICK_SECONDS = 60
REFRESH_EVERY = 300          # seconds between library scans asked of Jellyfin, at least
EPISODE_BUDGET = 900         # seconds of get_series_info calls per sync; the next sync carries on
BATCH_SERIES = 300           # episode lists read before the files are written...
BATCH_SECONDS = 300          # ...or after this long
CONTINUE_AFTER = 900         # a sync that ran out of time (or waited for the Channels DVR sync) carries on this soon
DAILY = 86400                # a full sync at least this often: new episodes of shows already there
STATUS_SECONDS = 30          # how long a reachability answer is reused by the status line
TIMEOUT = 30
LIBRARY_TIMEOUT = 120        # making a library starts its first scan, which Jellyfin may do before it answers
QC_SECONDS = 600             # a Quick Connect code is polled at most this long
GUIDE_POLL_TRIES = 12        # live TV: polls for programmes after saving a tuner/guide (the refresh queues async)
GUIDE_POLL_DELAY = 1.0       # seconds between those polls (tests set 0)
CHECK_FILE = "coax-check.txt"
COAX_STRM = re.compile(r"(\S+)/vod/[A-Za-z0-9_-]{1,64}/[me]/[^/\s]+\.[^/\s]+")   # what coax writes in a .strm file


class JellyfinError(Exception):
    """Jellyfin (or Emby) could not be reached or refused a call; the message is meant for the Status line.
    `status` is the HTTP status of a refusal (None when the server was not reached)."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


KIND_NAMES = {"movies": "Movies", "series": "TV Shows"}   # the folder and library of each kind
VERSION_LABELS = {"hd": "1080p", "4k": "4K", "dv": "4K Dolby Vision"}   # a movie's version name, by its copy tier
TIER_ORDER = ("hd", "4k", "dv")   # a show is the first tier there is


def library_names(planned):
    """The library name of each planned folder ({folder: name}): Movies or TV Shows."""
    return {folder: KIND_NAMES[entry[1]] for folder, entry in planned.items()}


def _main_language(items):
    """The language most of the provider's copies carry ("" for none), from its whole list so that picking titles
    never renames another: it and "" get no suffix in a title's name."""
    from app.providers import vod as vodcat
    counts = collections.Counter(vodcat.copy_language(item) for item in items if isinstance(item, dict))
    return counts.most_common(1)[0][0] if counts else ""


def _title_name(item, main, year=""):
    """"<Title (Year)>", with " - <LANG>" for a copy in another language than `main` (a title of its own). A
    language tag in front of the name ("FR: ") goes, as the "4K:" tags do."""
    from app.providers import vod as vodcat
    raw = str(item.get("name") or "")
    language = vodcat.copy_language(item)
    tag = vodcat._LANG.match(raw)
    if language and tag and tag.group(1).lower() == language and tag.group(1).isupper():
        raw = raw[tag.end():]
    title, year = vodcat.title_year(raw, year)
    name = "%s (%s)" % (title, year) if year else title
    return vodlib.safe_name("%s - %s" % (name, language.upper()) if language not in ("", main) else name)


def _show_name(show, main):
    return _title_name(show, main, show.get("year") or str(vodlib._year(show.get("release")) or ""))


def owner(content):
    """The provider id a .strm file plays from: "p1" from "<base>/vod/p1/m/123.mkv". The COAX_STRM shape is
    required (Dec 2026 review): a user's own .strm whose URL merely contains a segment equal to a provider id
    was treated as that provider's file (kept forever, forcing version renames on its same-named movies). The
    base is deliberately NOT compared (RevEngine review): after a Base URL change every existing .strm still
    carries the old base, and attribution must survive that or the keep-guard would delete protected files."""
    match = COAX_STRM.fullmatch((content or "").strip())
    if not match:
        return ""
    parts = match.group(0).split("/")
    return parts[-3] if len(parts) >= 3 else ""


def _chosen_groups(provider, vod, dest="jellyfin"):
    """(provider id, kind, group) of every group still chosen for Jellyfin (or Emby, `dest`): its Add all is on, or
    a title picked for it is in it."""
    pid = provider["id"]
    out = set()
    for kind, groups in zip(("movies", "series"), vodlib.server_all(provider, dest)):
        out.update((pid, kind, group) for group in groups)
    available = dict(zip(("movies", "series"), vodlib.selected(provider)))
    for kind, ids in zip(("movies", "series"), vodlib.server_picks(provider, dest)):
        ids = set(ids)
        for title in vod.get(kind) or []:
            if str(title.get("id")) in ids:
                out.update((pid, kind, group) for group in title.get("groups") or [] if group in available[kind])
    return out


def plan(provider, vod, episodes, base, dest="jellyfin"):
    """Every file Jellyfin (or Emby, `dest`) should have for one provider: {kind: {"files": {path inside the kind's
    folder: content}, "titles": n, "waiting": shows whose episodes are not read yet}}, kind "movies" or "series"."""
    from app.providers import vod as vodcat
    pid = provider["id"]
    avail_m, avail_s = (set(g) for g in vodlib.selected(provider))
    all_m, all_s = vodlib.server_all(provider, dest)
    pick_m, pick_s = vodlib.server_picks(provider, dest)
    out = {}

    def chosen(item, avail, everything, picked):
        """An Add all group carries a title; a hand-pick needs an available group that lists it."""
        groups = item.get("groups") or []
        return bool(everything.intersection(groups) or (picked and avail.intersection(groups)))

    def bucket(kind):
        return out.setdefault(kind, {"files": {}, "titles": 0, "waiting": 0})

    movies = [m for m in vod.get("movies") or []
              if m.get("id") is not None and chosen(m, avail_m, all_m, str(m["id"]) in pick_m)]
    main = _main_language(vod.get("movies") or [])
    titles, paths = set(), set()
    for movie in movies:
        b = bucket("movies")
        name = _title_name(movie, main, movie.get("year"))
        label = VERSION_LABELS[vodcat.copy_tier(movie)]
        if label != VERSION_LABELS["hd"]:
            name = "%s [%s]" % (name, label)   # a 4K or Dolby Vision copy is a title of its own
        if name.lower() not in titles:
            titles.add(name.lower())
            b["titles"] += 1
        # A second copy of the same title and tier (another provider) is a version of it, numbered.
        for n in range(1, 10000):
            rel = "%s/%s.strm" % (name, name) if n == 1 else "%s/%s - %d.strm" % (name, name, n)
            if rel.lower() not in paths:
                break
        paths.add(rel.lower())
        b["files"][rel] = "%s/vod/%s/m/%s.%s\n" % (base, pid, movie["id"], movie.get("ext") or "mp4")

    series = [s for s in vod.get("series") or []
              if s.get("id") is not None and chosen(s, avail_s, all_s, str(s["id"]) in pick_s)]
    main = _main_language(vod.get("series") or [])
    shows = {}   # lower-case show name -> (rank, name, show): the first tier there is, a hand-pick ahead of another
    for show in series:   # copy of that tier
        rank = (0, str(show["id"]) not in pick_s)
        name = _show_name(show, main)
        tier = vodcat.copy_tier(show)
        if tier != "hd":
            name = "%s [%s]" % (name, VERSION_LABELS[tier])   # a 4K or Dolby Vision copy is a show of its own
        if name.lower() not in shows or rank < shows[name.lower()][0]:
            shows[name.lower()] = (rank, name, show)
    for _rank, name, show in shows.values():
        b = bucket("series")
        eps, seen = {}, set()
        for ep in sorted((e for e in (episodes.get(show["id"]) or []) if isinstance(e, dict)),
                         key=lambda e: (_num(e.get("season")), _num(e.get("episode")))):
            if isinstance(ep.get("season"), bool) or isinstance(ep.get("episode"), bool):
                continue
            try:
                season, number = int(ep.get("season") or 0), int(ep.get("episode") or 0)
            except (TypeError, ValueError, OverflowError):
                try:
                    season, number = int(float(ep.get("season"))), int(float(ep.get("episode")))
                except (TypeError, ValueError, OverflowError):
                    continue
            if number <= 0 or abs(season) > 10 ** 6 or abs(number) > 10 ** 6 \
                    or (season, number) in seen or ep.get("id") is None:
                continue
            seen.add((season, number))
            eps["%s/Season %02d/%s - S%02dE%02d.strm" % (name, season, name, season, number)] = \
                "%s/vod/%s/e/%s.%s\n" % (base, pid, ep["id"], ep.get("ext") or "mp4")
        if not eps:
            b["waiting"] += 1
            continue
        b["titles"] += 1
        b["files"].update(eps)
    return out


def _version_path(rel, pid, taken, held):
    """The path of another provider's copy of a movie: "<rel> - <provider id>.strm", numbered when a file already has
    that name (a provider id can read like a copy's number), whatever the file system's case."""
    stem = rel[:-len(".strm")]
    for n in itertools.count(1):
        path = "%s - %s%s.strm" % (stem, pid, "" if n == 1 else " %d" % n)
        if path.lower() not in taken and held.get(path.lower(), pid) == pid:
            return path


def merge(plans, kept=None):
    """Every provider's plan ({provider id: plan()}, in provider order) as one folder per kind: {kind: {"files",
    "titles", "waiting"}}. Another provider's movie of the same name is one more version of it ("<Title (Year)> -
    <provider id>.strm"); its show of the same name is left out (the episode files would collide). `kept` ({kind:
    {lower-case path: provider id}}) lists the files of providers not read in this sync: they stay as they are, so a
    movie that would land on one is a version beside it, and a show they hold files of is theirs."""
    kept = kept or {}
    held_shows = {rel.split("/", 1)[0]: who for rel, who in (kept.get("series") or {}).items()}
    out = {}
    for pid, planned in plans.items():
        for kind, b in planned.items():
            m = out.setdefault(kind, {"files": {}, "titles": 0, "waiting": 0, "owners": {}, "taken": set()})
            m["waiting"] += b["waiting"]
            held = kept.get(kind) or {}
            for rel, content in b["files"].items():
                top = rel.split("/", 1)[0].lower()
                theirs = m["owners"].setdefault(top, pid) != pid
                if kind == "series":
                    if theirs or held_shows.get(top, pid) != pid:
                        continue
                elif theirs or rel.lower() in m["taken"] or held.get(rel.lower(), pid) != pid:
                    rel = _version_path(rel, pid, m["taken"], held)   # " - <label>": a version of it
                m["taken"].add(rel.lower())
                m["files"][rel] = content
    for m in out.values():
        m["titles"] = len({rel.split("/", 1)[0].lower() for rel in m["files"]})
        m.pop("owners")
        m.pop("taken")
    return out


def wanted_shows(provider, vod, dest="jellyfin"):
    """The provider's series that go to Jellyfin (or Emby, `dest`), hand-picks first, then newest (the panel's
    last_modified)."""
    avail = set(vodlib.selected(provider)[1])
    all_s = vodlib.server_all(provider, dest)[1]
    pick_s = vodlib.server_picks(provider, dest)[1]
    shows = [s for s in vod.get("series") or [] if s.get("id") is not None and
             (all_s.intersection(s.get("groups") or []) or
              (str(s["id"]) in pick_s and avail.intersection(s.get("groups") or [])))]
    return sorted(shows, key=lambda s: (str(s["id"]) not in pick_s, -_num(s.get("modified"))))


def _inside(root, path):
    """True when path is root itself or below it (both as given, after normalizing; never through '..')."""
    root, path = os.path.normpath(root), os.path.normpath(path)
    return path == root or path.startswith(root.rstrip("/") + "/")


class Jellyfin:
    """Writes the .strm files, keeps the Movies and TV Shows libraries, asks Jellyfin to scan. The same class serves
    Emby (app/emby.py), whose API coax uses is Jellyfin's: DEST names the config block, the destination of the
    On demand choices ("<dest>_all", "<dest>_picks") and the state file."""

    DEST = "jellyfin"
    LABEL = "Jellyfin"
    FOLDER_ENV = "JELLYFIN_FOLDER"
    NO_KEY = "Connect to Jellyfin in Settings (or set its URL and an API key)."
    REFUSED = ("Jellyfin refused the sign-in or API key (%s); Connect again, or make a key in Jellyfin's Dashboard, "
               "API Keys")

    def __init__(self, store, data_dir, busy=None):
        self.store = store
        self.log = logging.getLogger("coax." + self.DEST)
        self.server_folder = self.DEST + "_folder"   # the folder as the server sees it (a config key)
        self.state_path = os.path.join(data_dir, "cache", "%s-state.json" % self.DEST)
        self.busy = busy or (lambda pid: False)   # True while the Channels DVR sync reads that provider's episodes
        self._lock = threading.Lock()              # one sync at a time
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._wanted = False
        self._thread = None
        self._stamps = {}                          # provider id -> its movie and series list's (mtime, size)
        self._reach = (0.0, None, None)            # (when, (url, key), answer) for the status line
        self._local = threading.local()            # a session per thread: the sync thread and status requests
        self._qc = {}                              # Quick Connect id -> {"url", "secret", "code", "started"}
        self._lock_qc = threading.Lock()
        self.running = ""
        self.state = self._load()

    # -- state ------------------------------------------------------------------------------------------------------
    def _load(self):
        from app.providers import vod as vodcat
        data = vodcat._load_json(self.state_path)
        data = data if isinstance(data, dict) else {}
        for key in ("folders", "libraries", "livetv"):
            if not isinstance(data.get(key), dict):
                data[key] = {}
            else:
                # Inner values are read as dicts by status/sync: drop anything else.
                data[key] = {k: v for k, v in data[key].items() if isinstance(v, dict)}
        for key in ("last_sync", "last_try", "continue_at", "last_refresh"):
            v = data.get(key)
            # Finite bounded timestamps only (range-checked before any float conversion):
            # a corrupt state file must not raise in _due()/status() on every tick.
            data[key] = v if isinstance(v, (int, float)) and not isinstance(v, bool) \
                and 0 <= v <= 4102444800 else 0
        # Inner fields are read as hashable names / summable counts by _names()/status():
        # coerce wrong shapes away (provider/kind/group names str-or-None, counts numeric).
        for entry in data["folders"].values():
            for k in ("provider", "kind", "group"):
                if k in entry:
                    entry[k] = entry[k].strip() if isinstance(entry[k], str) else None
            for k in ("files", "titles", "waiting"):
                if k in entry:
                    entry[k] = _num(entry[k])
        for entry in data["libraries"].values():
            for k in ("folder", "path", "kind", "provider", "group"):
                if k in entry:
                    entry[k] = entry[k].strip() if isinstance(entry[k], str) else ""
        if isinstance(data.get("error"), str):
            data["error"] = data["error"].strip()
        elif "error" in data:
            data["error"] = ""
        if "refresh_due" in data:
            data["refresh_due"] = data["refresh_due"] is True
        if not isinstance(data.get("device_id"), str):
            data["device_id"] = ""   # empty regenerates on next use; a list/dict would corrupt the auth header
        else:
            data["device_id"] = data["device_id"].strip()   # whitespace-only regenerates too
        for entry in data["livetv"].values():
            for k in ("url", "xmltv_url", "tuner_id", "guide_id", "name", "error", "dest_url",
                      "base_url", "added_at", "programmes_at", "updated_at"):
                if k in entry:
                    entry[k] = entry[k].strip() if isinstance(entry[k], str) else ""
            for k in ("urls", "guide_paths"):
                if k in entry:
                    vals = entry[k]
                    entry[k] = [v.strip() for v in vals if isinstance(v, str)] \
                        if isinstance(vals, list) else []
            if "shadowed" in entry:
                entry["shadowed"] = entry["shadowed"] is True
        for key in ("files", "series_left"):
            if key in data:
                data[key] = _num(data[key])
        return data

    def _save(self):
        from app.providers.catalog import atomic_write_json
        atomic_write_json(self.state_path, self.state)

    # -- Jellyfin's API ---------------------------------------------------------------------------------------------
    def _call(self, settings, method, path, params=None, body=None, timeout=TIMEOUT):
        import requests
        session = getattr(self._local, "session", None)
        if session is None:
            session = self._local.session = requests.Session()
        key = self._token(settings)
        url = (settings.get("url") or "").rstrip("/") + path
        auth = 'MediaBrowser Client="coax", Device="coax", DeviceId="%s", Version="%s"' % (self.device_id(), _version())
        if key:
            auth += ', Token="%s"' % key
        # Jellyfin 12 reads the token only from Authorization (X-Emby-Token alone answers 401, checked on 12.4);
        # older servers read the X-Emby headers. All are sent.
        headers = {"Accept": "application/json", "Authorization": auth, "X-Emby-Authorization": auth}
        if key:
            headers["X-Emby-Token"] = key
        try:
            resp = session.request(method, url, params=params, json=body, headers=headers, timeout=timeout)
        except requests.RequestException as exc:
            raise JellyfinError("could not reach %s at %s: %s" % (self.LABEL, settings.get("url"),
                                                                  exc.__class__.__name__))
        try:
            return self._answer(resp, method, path)
        finally:
            resp.close()

    def _answer(self, resp, method, path):
        if resp.status_code in (401, 403):
            raise JellyfinError(self.REFUSED % resp.status_code, resp.status_code)
        if not 200 <= resp.status_code < 300:
            detail = (resp.text or "").strip()[:200] or resp.reason
            raise JellyfinError("%s answered %s for %s %s: %s" % (self.LABEL, resp.status_code, method, path, detail),
                                resp.status_code)
        try:
            return resp.json()
        except ValueError:
            return None

    def _libraries(self, settings):
        """Jellyfin's libraries: {name: {"paths": [...], "type": collection type}}."""
        out = {}
        answer = self._call(settings, "GET", "/Library/VirtualFolders") or []
        if isinstance(answer, dict):
            answer = answer.get("Items") or []   # the paged form ({"Items": [...]}) some versions answer with
        for item in answer:
            if isinstance(item, dict) and item.get("Name"):
                out[item["Name"]] = {"paths": [str(p) for p in item.get("Locations") or []],
                                     "type": item.get("CollectionType") or "",
                                     "id": str(item.get("ItemId") or item.get("Id") or ""),   # Emby: id and Guid
                                     "guid": str(item.get("Guid") or "")}
        return out

    # -- Live TV (per-lineup tuner + XMLTV guide) -------------------------------------------------------------------
    # The connector the live syncer (app/livetv.py) drives. Same ownership discipline as the VOD libraries: the
    # server-issued tuner/guide Ids are recorded (lineup block + state["livetv"]) the moment they are known, and
    # nothing is ever deleted that coax did not record. Emby overrides only the _live_* hooks (app/emby.py).

    def _live_tuner_type(self, settings):
        return "m3u"

    def _live_guide_type(self, settings):
        return "xmltv"

    def _live_guide_params(self):
        return {}

    def _live_call(self, settings, method, path, params=None, body=None, timeout=TIMEOUT):
        return self._call(settings, method, path, params=params, body=body, timeout=timeout)

    def _live_after_provision(self, settings, lineup_id, dest_url=None):
        pass    # Emby records a channel-mapping audit here; Jellyfin has nothing to add.

    def _live_recorded(self, cfg, lineup_id):
        """(tuner_id, guide_id) recorded for a lineup, as one whole record: ids and the
        destination they were recorded against stay together (mixing the block's ids with
        the state's destination can return no ids for a tuner the current server holds,
        and Remove would clear the record without ever deleting it). The state entry
        stamped for the current destination is authoritative — including explicit empty
        ids from a save whose config mirror failed; else the block so stamped. Ids
        recorded against another destination, or with no recorded destination at all (a
        record from before dest_url was stamped) while a destination URL is configured
        now, are not evidence of ownership on the current server (a replaced
        Jellyfin/Emby may reuse Ids), so they are ignored. With no URL configured there
        is no identity to distrust against (a fresh install), and the block's record is
        trusted as before."""
        lineup = _find_live_lineup(cfg, lineup_id, missing_ok=True) or {}
        block = lineup.get(self.DEST) or {}
        entry = (self.state.get("livetv") or {}).get(lineup_id) or {}
        identity = _dest_identity(cfg.get(self.DEST) or {})

        def stamped(record):
            return _str_or_empty(record.get("dest_url")).rstrip("/")

        if identity:
            if stamped(entry) == identity:
                chosen = entry
            elif stamped(block) == identity:
                chosen = block
            else:
                return "", ""
        else:
            chosen = block or entry
        return _str_or_empty(chosen.get("tuner_id")), _str_or_empty(chosen.get("guide_id"))

    def _live_save(self, lineup_id, dest_url=None, **fields):
        """Merge fields into state["livetv"][lineup_id] and the lineup block (ids/name), then persist both.
        `dest_url` is the destination identity captured by the caller when its request started
        (_dest_identity(settings) in _provision): the store is never re-read for it here, so a URL
        changed mid-flight records the Ids under the server actually talked to, not the new one.
        A caller that captures nothing (dest_url=None) leaves any recorded dest_url as it is."""
        identity = (str(dest_url or "")).strip().rstrip("/")
        if identity:
            fields["dest_url"] = identity
        entry = dict(self.state.setdefault("livetv", {}).get(lineup_id) or {})
        entry.update(fields)
        self.state["livetv"][lineup_id] = entry
        self._save()
        lineup_id_ = lineup_id

        def blot(c):
            lu = _find_live_lineup(c, lineup_id_, missing_ok=True)
            if lu is None:
                return
            block = dict(lu.get(self.DEST) or {})
            # Incarnation guard: never mirror this entry onto a block stamped for a
            # different incarnation (same-id lineup deleted and recreated while a late
            # save — programme poll, audit hook — was in flight): the recreated lineup
            # would gain the old incarnation's ids/opt-in without ever provisioning.
            _cur_added = _str_or_empty(block.get("added_at"))
            _ent_added = _str_or_empty(entry.get("added_at"))
            if _cur_added and _ent_added and _cur_added != _ent_added:
                return
            for key in ("tuner_id", "guide_id", "name", "added_at", "dest_url"):
                # Mirror the state entry, including an explicit "" clear (a recreated tuner
                # clearing guide_id): copying only truthy values would leave the stale Id
                # in the block beside the new tuner. added_at mirrors only when this save
                # explicitly stamps it: a stale state stamp must not be mirrored onto an
                # unstamped block (it would fake this incarnation's stamp and trip the
                # provision incarnation guard on the next check).
                if key == "added_at" and "added_at" not in fields:
                    continue
                if key in entry and entry[key] is not None:
                    block[key] = entry[key]
            if block:
                lu[self.DEST] = block
        self.store.update(blot)

    def _live_config(self, settings):
        """The server's livetv config ({"TunerHosts": [...], "ListingProviders": [...]}), GET-first."""
        answer = self._live_call(settings, "GET", "/System/Configuration/livetv") or {}
        return {"TunerHosts": answer.get("TunerHosts") or [], "ListingProviders": answer.get("ListingProviders") or []}

    def provision(self, lineup_id):
        """Create or update this lineup's tuner + scoped XMLTV guide on the server. Returns the recorded dict."""
        with self._lock:
            return self._provision(lineup_id)

    def _provision(self, lineup_id):
        cfg = self.store.get()
        settings = cfg.get(self.DEST) or {}
        if settings.get("live_enabled") is not True:
            raise JellyfinError("%s live TV is switched off in Settings, Outputs" % self.LABEL, 400)
        if not (settings.get("url") or "").strip() or not self._token(settings):
            raise JellyfinError(self.NO_KEY, 400)
        lineup = _find_live_lineup(cfg, lineup_id)
        m3u_url, xml_url = _live_urls(cfg, lineup_id)
        name = "coax " + (lineup.get("name") or lineup_id)
        # J2: the destination identity of this request, captured with the settings it calls
        # with. Every save below stamps it, so a URL changed mid-flight cannot relabel records
        # made on the old server as the new server's.
        dest_url = _dest_identity(settings)
        recorded_tuner, recorded_guide = self._live_recorded(cfg, lineup_id)
        entry = dict(self.state.get("livetv", {}).get(lineup_id) or {})
        # Incarnation guard: a same-id lineup deleted and recreated while this provision
        # runs must not receive this incarnation's tuner/guide ids (its opt-in never
        # consented to them). Saves below re-check the block's added_at stamp against
        # the one captured here (or the one this provision itself stamps further down;
        # a block absent at the start is fine — its blot write creates it, and a
        # recreation's fresh {} opt-in is exactly what the queued provision wants).
        initial_added = _str_or_empty((lineup.get(self.DEST) or {}).get("added_at"))
        stamped_added = []
        # Urls saved by earlier attempts (state entry + block), captured before any save
        # below can overwrite them: adoption searches these even after a Base URL change.
        _blk0 = (lineup.get(self.DEST) or {})
        _saved_tuner_urls = {u for u in [entry.get("url") or "", _str_or_empty(_blk0.get("url")), *(entry.get("urls") or [])] if u}
        _saved_guide_paths = {u for u in [entry.get("xmltv_url") or "", _str_or_empty(_blk0.get("xmltv_url")), *(entry.get("guide_paths") or [])] if u}
        initial_had_block = self.DEST in lineup

        def _still_same_lineup():
            lu = _find_live_lineup(self.store.get(), lineup_id, missing_ok=True)
            if lu is None:
                return False
            if initial_had_block and self.DEST not in lu:
                return False   # the opt-in block we started from was stripped mid-provision
            cur = _str_or_empty((lu.get(self.DEST) or {}).get("added_at"))
            return cur == initial_added or cur in stamped_added
        created = not recorded_tuner
        try:
            conf = self._live_config(settings)
            tuner = next((t for t in conf["TunerHosts"] if recorded_tuner and t.get("Id") == recorded_tuner), None)
            if tuner is None:
                # A partially created tuner (lost create answer) sits at the URL saved
                # before that attempt — which a since-changed Base URL has moved away
                # from today's computed Url. Search both before creating a duplicate.
                _urls = {m3u_url} | _saved_tuner_urls
                tuner = next((t for t in conf["TunerHosts"] if t.get("Url") in _urls), None)
            # No display-name fallback: two lineups can be named News (both "coax News"), so a name
            # match is not proof of ownership and would rewrite the other lineup's tuner. Without a
            # recorded Id or the exact URL, create a tuner instead of adopting one.
            created = tuner is None
            payload = dict(tuner or {})
            # I1: only a tuner actually found in GET-first may be updated by Id. Sending a recorded
            # Id the server no longer has creates nothing server-side (a phantom record, owed forever).
            payload.update({"Id": (tuner or {}).get("Id") or "",
                            "Type": self._live_tuner_type(settings) or (tuner or {}).get("Type") or "m3u",
                            "Url": m3u_url, "FriendlyName": name,
                            "TunerCount": 0, "AllowStreamSharing": True,
                            "ImportFavoritesOnly": False, "EnableStreamLooping": False})
            # Persist the Urls being attempted BEFORE the create POST: if the answer is
            # lost (a timeout after the server committed), Remove's adoption searches
            # these saved values even after a later Base URL change moved the computed
            # ones — otherwise the committed tuner/guide is orphaned undiscoverable.
            # The save is stamped for THIS destination but carries only the recorded ids
            # _live_recorded returned (this server's, or empty): a previous server's ids
            # are never relabeled for this one, and discovery on this destination stays
            # authorized for the urls adopted from it.
            if not _still_same_lineup():
                raise JellyfinError("%s changed during provisioning; retrying" % lineup_id, 409)
            # Urls accumulate across attempts (state-only lists): every Url a create was
            # ever attempted/committed at stays searchable by adoption after Base URL
            # changes — a single overwritten slot loses the committed object each hop.
            self._live_save(lineup_id, dest_url=dest_url,
                            tuner_id=recorded_tuner, guide_id=recorded_guide,
                            urls=sorted(_saved_tuner_urls | {m3u_url}),
                            guide_paths=sorted(_saved_guide_paths | {xml_url}))
            answer = self._live_call(settings, "POST", "/LiveTv/TunerHosts", body=payload, timeout=LIBRARY_TIMEOUT)
            tuner_id = (answer or {}).get("Id") if isinstance(answer, dict) else None
            if not tuner_id:
                # Creation answers no body (204): read the Id back by Url. Never POST blank-Id twice.
                conf = self._live_config(settings)
                found = next((t for t in conf["TunerHosts"] if t.get("Url") == m3u_url), None)
                tuner_id = (found or {}).get("Id") or ""
            if not tuner_id:
                raise JellyfinError("%s saved the tuner but gave back no Id for %s; will adopt it by URL next sync"
                                    % (self.LABEL, m3u_url))
            now = _iso(time.time())
            # J3: a tuner created (or adopted) here under a new Id is a new tuner, and the guide
            # recorded against the previous one is not its guide — but its Id is kept until the
            # guide save below repopulates it: clearing it here, before the guide update, would
            # lose the only reference to the old guide if that update fails (Retry then adopts
            # it by Id/path and re-points it; Remove in the window can still delete it).
            tuner_fields = {"tuner_id": tuner_id, "name": name, "url": m3u_url, "xmltv_url": xml_url,
                            "base_url": ((cfg.get("server") or {}).get("base_url") or ""),
                            "programmes_at": ""}   # re-provisioning: stale readiness clears until the poll re-confirms
            if recorded_guide:
                # Seed the chosen guide id into the state entry whatever it held before
                # (another destination's guide, or nothing): this save re-stamps the entry
                # for dest_url, and without the seed the chosen guide's only reference is
                # lost if the guide update below then fails — a later Remove would delete
                # the replacement tuner and orphan that guide. The foreign guide this
                # replaces keeps its own reference in its destination's block record.
                tuner_fields["guide_id"] = recorded_guide
            elif (entry.get("guide_id") or "") != recorded_guide:
                # No chosen guide to seed and the entry's guide id is not this record's
                # (even when the tuner id is unchanged): clear it, or a later Remove on
                # this server — the entry is about to be stamped for dest_url — could
                # adopt or delete an unrelated guide carrying that id.
                tuner_fields["guide_id"] = ""
            if not _still_same_lineup():
                raise JellyfinError("%s changed during provisioning; retrying" % lineup_id, 409)
            self._live_save(lineup_id, dest_url=dest_url, **tuner_fields)
            entry = dict(self.state["livetv"][lineup_id])
            if initial_added:
                entry["added_at"] = initial_added   # adopt the Add-route block stamp: one incarnation, one stamp
            else:
                entry.setdefault("added_at", now)
            stamped_added.append(entry["added_at"])
            self._live_save(lineup_id, dest_url=dest_url, added_at=entry["added_at"])

            conf = self._live_config(settings)
            guide = next((p for p in conf["ListingProviders"] if recorded_guide and p.get("Id") == recorded_guide), None)
            if guide is None:
                _paths = {xml_url} | _saved_guide_paths
                guide = next((p for p in conf["ListingProviders"] if p.get("Path") in _paths), None)
            gpayload = dict(guide or {})
            # I1 twin: only a guide actually found may be updated by Id; otherwise create ("").
            gpayload.update({"Id": (guide or {}).get("Id") or "",
                             "Type": self._live_guide_type(settings) or (guide or {}).get("Type") or "xmltv",
                             "Path": xml_url,
                             "EnableAllTuners": False, "EnabledTuners": [tuner_id]})
            answer = self._live_call(settings, "POST", "/LiveTv/ListingProviders", params=self._live_guide_params(),
                                     body=gpayload, timeout=LIBRARY_TIMEOUT)
            guide_id = (answer or {}).get("Id") if isinstance(answer, dict) else None
            if not guide_id:
                conf = self._live_config(settings)
                found = next((p for p in conf["ListingProviders"] if p.get("Path") in ({xml_url} | _saved_guide_paths)), None)
                guide_id = (found or {}).get("Id") or ""
            if not guide_id:
                raise JellyfinError("%s saved the guide but gave back no Id for %s; will adopt it by path next sync"
                                    % (self.LABEL, xml_url))
            if not _still_same_lineup():
                raise JellyfinError("%s changed during provisioning; retrying" % lineup_id, 409)
            self._live_save(lineup_id, dest_url=dest_url, guide_id=guide_id, error="")
        except JellyfinError as exc:
            entry = dict(self.state.get("livetv", {}).get(lineup_id) or {})
            entry["error"] = str(exc)
            self.state.setdefault("livetv", {})[lineup_id] = entry
            self._save()
            raise
        if not _still_same_lineup():
            raise JellyfinError("%s changed during provisioning; retrying" % lineup_id, 409)
        self._live_after_provision(settings, lineup_id, dest_url=dest_url)
        programmes_at = self._live_poll_programmes(settings, tuner_id)
        if programmes_at and _still_same_lineup():
            self._live_save(lineup_id, dest_url=dest_url, programmes_at=programmes_at,
                            updated_at=_iso(time.time()))
        entry = self.state["livetv"][lineup_id]
        return {"created": created, "tuner_id": entry.get("tuner_id", ""), "guide_id": entry.get("guide_id", ""),
                "name": entry.get("name", name), "url": m3u_url, "xmltv_url": xml_url,
                "programmes_at": entry.get("programmes_at") or None}

    def _live_poll_programmes(self, settings, tuner_id=""):
        """Poll until the server reports guide programmes (its saves queue the guide refresh). Bounded; None on timeout.
        Channel evidence is scoped to this tuner when items carry a TunerId; server-wide
        GuideInfo dates alone never confirm THIS lineup's guide."""
        seen_scoped = False   # latched: once scoped channels appear, GuideInfo never confirms later attempts
        for attempt in range(GUIDE_POLL_TRIES):
            try:
                channels = self._live_call(settings, "GET", "/LiveTv/Channels")
                if isinstance(channels, dict):
                    channels = channels.get("Items") or []
                if channels is not None and not isinstance(channels, list):
                    seen_scoped = True   # garbage shape: never confirm via GuideInfo either
                    channels = []
                if channels and tuner_id and any(isinstance(c, dict) and "TunerId" in c for c in channels):
                    seen_scoped = True
                    if any(isinstance(c, dict) and c.get("TunerId") == tuner_id for c in channels):
                        return _iso(time.time())
                    # Scoped channels exist but none is ours: skip GuideInfo this attempt.
                elif channels:
                    return _iso(time.time())
                if seen_scoped:
                    info = None
                else:
                    info = self._live_call(settings, "GET", "/LiveTv/GuideInfo")
                if isinstance(info, dict) and info.get("StartDate") and info.get("EndDate"):
                    return _iso(time.time())
            except JellyfinError:
                pass    # the refresh is still running server-side; keep polling within the bound
            if attempt < GUIDE_POLL_TRIES - 1 and GUIDE_POLL_DELAY:
                time.sleep(GUIDE_POLL_DELAY)
        return None

    def remove(self, lineup_id, expected_block=None):
        """Delete this lineup's recorded tuner+guide only. A block/state with no recorded Ids still
        clears (zero DELETEs, cleared=True); with neither block nor state, nothing is cleared.

        expected_block (the syncer's gone-sweep passes the block it saw when it decided
        cleanup — a dict, or False for "no block"): the block Remove may clear is that
        snapshot, not whatever a same-id recreation wrote while this Remove waited for
        the connector lock. None (the route's Remove) takes the current block as-is."""
        with self._lock:
            cfg = self.store.get()
            settings = cfg.get(self.DEST) or {}
            tuner_id, guide_id = self._live_recorded(cfg, lineup_id)
            _lu0 = _find_live_lineup(cfg, lineup_id, missing_ok=True)
            if expected_block is None:
                before_had_block = _lu0 is not None and self.DEST in _lu0
                before_blk = dict((_lu0 or {}).get(self.DEST) or {})
            elif expected_block is False:
                before_had_block, before_blk = False, {}
            else:
                before_had_block, before_blk = True, dict(expected_block)
            before_had_state = lineup_id in (self.state.get("livetv") or {})
            if (before_had_block or before_had_state or expected_block is not None):
                # A create whose answer was lost (timeout) can have committed server-side
                # with no recorded Id: adopt by the exact Url/Path provisioning uses, or
                # Remove would clear the local record and orphan the server object. Only
                # for this destination's own incarnation: a block/state stamped for another
                # server never authorizes discovery deletions on this one (a same-Url
                # tuner manually configured here is not ours to delete).
                # Authorize when either whole record (block or state) is stamped for the
                # current destination — _live_recorded prefers the state record, so a
                # stale block stamp must not veto discovery the state record authorizes.
                _dests = {x for x in (_str_or_empty(before_blk.get("dest_url")).rstrip("/"),
                                      _str_or_empty(((self.state.get("livetv") or {}).get(lineup_id) or {}).get("dest_url")).rstrip("/")) if x}
                # Authorized by: the sweep (expected_block given — deleted-lineup cleanup
                # by our Url convention), a record stamped for this destination, or a
                # partial recorded id. A fresh unstamped {} opt-in authorizes nothing: a
                # same-Url object manually configured there is not ours to delete. And a
                # record stamped for ANOTHER destination never authorizes discovery on
                # this one, sweep or not (the sweep's objects live on that other server).
                if not (_dests and _dest_identity(settings) not in _dests) and \
                        (expected_block is not None or _dest_identity(settings) in _dests or tuner_id or guide_id):
                    # Search the URLs the record was actually provisioned with (saved in
                    # state/block) as well as today's computed ones: a Base URL change
                    # since the lost create moved the computed Url/Path, and searching
                    # only the new ones would orphan the installed objects.
                    entry0 = (self.state.get("livetv") or {}).get(lineup_id) or {}
                    try:
                        computed_m3u, computed_xml = _live_urls(cfg, lineup_id)
                    except JellyfinError:
                        computed_m3u = computed_xml = ""
                    tuner_urls = {u for u in [entry0.get("url") or "", _str_or_empty(before_blk.get("url")), computed_m3u,
                                              *(entry0.get("urls") or [])] if u}
                    guide_urls = {u for u in [entry0.get("xmltv_url") or "", _str_or_empty(before_blk.get("xmltv_url")), computed_xml,
                                              *(entry0.get("guide_paths") or [])] if u}
                    try:
                        conf = self._live_config(settings)
                    except JellyfinError:
                        # Discovery failed after a possibly-committed create: keep the
                        # block/state for a retry instead of clearing the only pointers
                        # and orphaning the undiscovered server objects. (Fully recorded
                        # ids need no discovery: deletes by id proceed below.)
                        if not tuner_id or not guide_id:
                            raise
                        conf = None
                    if conf is not None:
                        # GET-first also for recorded ids: a recorded Id the server no
                        # longer holds (deleted server-side, recreated at the same Url)
                        # is stale — adopt the live object by Url/Path instead of
                        # deleting the stale Id (404-tolerated) and orphaning the live one.
                        if not tuner_id or tuner_id not in {t.get("Id") for t in conf["TunerHosts"]}:
                            tuner_id = next((t.get("Id") or "" for t in conf["TunerHosts"] if t.get("Url") in tuner_urls), tuner_id)
                        if not guide_id or guide_id not in {p.get("Id") for p in conf["ListingProviders"]}:
                            guide_id = next((p.get("Id") or "" for p in conf["ListingProviders"] if p.get("Path") in guide_urls), guide_id)
            before_added = _str_or_empty((self.state.get("livetv", {}).get(lineup_id) or {}).get("added_at"))
            if not tuner_id and not guide_id:
                lineup = _find_live_lineup(cfg, lineup_id, missing_ok=True)
                had_block = lineup is not None and self.DEST in lineup
                had_state = lineup_id in (self.state.get("livetv") or {})
                if not had_block and not had_state:
                    return {"removed_tuner": False, "removed_guide": False, "cleared": False}
                # fall through: zero DELETEs, then pop block+state below
            removed_guide = removed_tuner = False
            # Jellyfin/Emby remove these by query parameter (DELETE ...?id=…), not by an
            # Id-suffixed path: the path form answers 404, which _live_delete would take for
            # already-gone while the record stayed on the server.
            if guide_id:
                self._live_delete(settings, "/LiveTv/ListingProviders", guide_id)
                removed_guide = True
            if tuner_id:
                self._live_delete(settings, "/LiveTv/TunerHosts", tuner_id)
                removed_tuner = True

            outcome = {}

            def clear(c):
                # Records (popped, block_still_present) in outcome: the caller derives
                # `cleared` from what actually happened — a kept block (recreated
                # mid-Remove, or an ids guard) must not report cleared. (Not via
                # store.update's return: not every store double returns it.)
                lu = _find_live_lineup(c, lineup_id, missing_ok=True)
                if lu is None:
                    outcome["r"] = (True, False)
                    return True, False
                # Only pop the block this Remove actually deleted for: a lineup recreated
                # (and re-opted) while the remote deletes ran carries a fresh block whose
                # ids are not the ones just removed — popping it would strand its opt-in
                # (its queued provision then never sees a block to act on).
                blk = lu.get(self.DEST) or {}
                # The block changed while the deletes ran (a lineup recreated and re-opted
                # under the same id, its fresh {} opt-in included): it is not the block
                # this Remove set out to clear, whatever its stamps say — keep it. This
                # guards the no-recorded-ids path too, where the ids tests below would
                # otherwise pop a fresh empty opt-in that happens to match "" == "".
                if (self.DEST in lu) != before_had_block or dict(blk) != before_blk:
                    outcome["r"] = (False, self.DEST in lu)
                    return False, self.DEST in lu
                # A newer incarnation (added_at past the one Remove started with, e.g.
                # recreated and re-provisioned while deletes ran) keeps its block.
                blk_added = _str_or_empty(blk.get("added_at"))
                if blk_added and before_added and blk_added != before_added:
                    outcome["r"] = (False, True)
                    return False, True
                # A block stamped for another destination is a stale record, not a fresh
                # incarnation: popping it is exactly the cleanup Remove was asked for.
                # (An unstamped block is not stale by this test: a recreated lineup's fresh
                # {} opt-in carries no stamp yet and must survive — the ids guard below
                # already protects it whenever anything was actually deleted remotely.)
                blk_dest = _str_or_empty(blk.get("dest_url")).rstrip("/")
                if blk_dest and blk_dest != _dest_identity(settings) and \
                        (blk.get("tuner_id") or "") != tuner_id:
                    lu.pop(self.DEST, None)
                    outcome["r"] = (True, False)
                    return True, False
                if (blk.get("tuner_id") or "") != tuner_id or (blk.get("guide_id") or "") != guide_id:
                    # This Remove's own opt-in, not a recreation's (the changed-block and
                    # added_at guards above already returned for those): pop it, or the
                    # lineup stays opted in — under a stale mirror's older ids, under an
                    # empty {} block whose ids were never mirrored (only the state record
                    # just deleted carried them), or under a legacy unstamped record this
                    # destination distrusts (no DELETEs were sent for it, by design).
                    lu.pop(self.DEST, None)
                    outcome["r"] = (True, False)
                    return True, False
                lu.pop(self.DEST, None)
                outcome["r"] = (True, False)
                return True, False
            self.store.update(clear)
            popped, block_present = outcome.get("r", (False, before_had_block))
            # The state record described the objects just deleted: pop it even when a
            # recreated block survives (its provision re-records fresh ids); but report
            # cleared only when no block remains opted in under the removed ids.
            self.state.get("livetv", {}).pop(lineup_id, None)
            self._save()
            return {"removed_tuner": removed_tuner, "removed_guide": removed_guide,
                    "cleared": bool(popped or not block_present)}

    def _live_delete(self, settings, path, record_id):
        try:
            self._live_call(settings, "DELETE", path, params={"id": record_id})
        except JellyfinError as exc:
            if exc.status != 404:     # already gone is the goal state; anything else keeps the records for retry
                raise

    def live_status(self, lineup_id):
        """What the server has for this lineup. Never raises for server problems (mirrors channels_dvr.status)."""
        # Read the live records without taking self._lock: the VOD sync holds that lock across
        # provider episode fetches, and a status request must not wait for VOD work (or time
        # out in the browser) when the live record itself is a cheap snapshot.
        cfg = self.store.get()
        settings = cfg.get(self.DEST) or {}
        entry = dict((self.state.get("livetv") or {}).get(lineup_id) or {})
        identity = _dest_identity(settings)
        recorded_at = str(entry.get("dest_url") or "").strip().rstrip("/")
        stale_dest = bool(recorded_at and identity and recorded_at != identity)
        # One whole record (see _live_recorded): ids and their destination stay together.
        tuner_id, guide_id = self._live_recorded(cfg, lineup_id)
        out = {"in_server": False, "tuner_id": tuner_id, "guide_id": guide_id,
               "programmes_at": None if stale_dest else entry.get("programmes_at"),
               "shadowed": False, "error": entry.get("error", "")}
        if not (settings.get("url") or "").strip() or not self._token(settings):
            return out
        try:
            conf = self._live_config(settings)
        except JellyfinError as exc:
            out["error"] = str(exc)
            return out
        if tuner_id:
            out["in_server"] = any(t.get("Id") == tuner_id for t in conf["TunerHosts"])
        xml_url = "" if stale_dest else (entry.get("xmltv_url") or "")
        if not xml_url:
            try:
                _m3u_url, xml_url = _live_urls(cfg, lineup_id)
            except JellyfinError:
                xml_url = ""
        _own_xmls = {u for u in (xml_url, entry.get("xmltv_url") or "") if u}
        try:
            _own_xmls.add(_live_urls(cfg, lineup_id)[1])
        except JellyfinError:
            pass
        for p in conf["ListingProviders"]:
            if guide_id and p.get("Id") == guide_id:
                continue
            # M5: coax's own guide is not a competitor: its EnabledTuners naming our tuner is by
            # construction, so flagging it would be a self-shadow. The recorded Path/Url match
            # alone proves ownership -- also when the recorded guide_id is stale and the guide
            # was recreated server-side under a new Id (M5 residual: Id mismatch must not
            # resurrect the self-shadow), or when the provider carries no Id.
            if p.get("Path") in _own_xmls or p.get("Url") in _own_xmls:
                continue
            if p.get("EnableAllTuners") or (tuner_id and tuner_id in (p.get("EnabledTuners") or [])):
                out["shadowed"] = True
        if lineup_id in (self.state.get("livetv") or {}):     # persist, so the syncer's summary() can read it without HTTP
            # Never wait on the VOD sync for this best-effort write: if the lock is busy this
            # poll skips the save and the next poll persists the flag.
            if self._lock.acquire(blocking=False):
                try:
                    if lineup_id in (self.state.get("livetv") or {}):
                        entry = self.state["livetv"][lineup_id]
                        if entry.get("shadowed") != out["shadowed"]:   # only on a change: this runs per poll
                            entry["shadowed"] = out["shadowed"]
                            self._save()
                finally:
                    self._lock.release()
        return out

    def _library_options(self, path):
        return {"PathInfos": [{"Path": path}], "EnableRealtimeMonitor": False, "SaveLocalMetadata": False,
                # Chapter images and trickplay read the whole video: each would hold a provider line for hours.
                "EnableChapterImageExtraction": False, "ExtractChapterImagesDuringLibraryScan": False,
                "EnableTrickplayImageExtraction": False, "ExtractTrickplayImagesDuringLibraryScan": False}

    def _add_library(self, settings, name, kind, path):
        options = self._library_options(path)
        self._call(settings, "POST", "/Library/VirtualFolders",
                   params={"name": name, "collectionType": "movies" if kind == "movies" else "tvshows",
                           "refreshLibrary": "true", "paths": path},
                   body={"LibraryOptions": options}, timeout=LIBRARY_TIMEOUT)

    def _rename_library(self, settings, name, new_name):
        self._call(settings, "POST", "/Library/VirtualFolders/Name",
                   params={"name": name, "newName": new_name, "refreshLibrary": "false"}, timeout=LIBRARY_TIMEOUT)

    def _add_library_path(self, settings, name, path):
        self._call(settings, "POST", "/Library/VirtualFolders/Paths", params={"refreshLibrary": "false"},
                   body={"Name": name, "Path": path, "PathInfo": {"Path": path}}, timeout=LIBRARY_TIMEOUT)

    def _remove_library_path(self, settings, name, path):
        self._call(settings, "DELETE", "/Library/VirtualFolders/Paths",
                   params={"name": name, "path": path, "refreshLibrary": "false"}, timeout=LIBRARY_TIMEOUT)

    @staticmethod
    def _candidates(wanted, kind, limit=100):
        """Library names to try, in order: its own name (Movies, TV Shows), then with "coax"."""
        yield wanted
        for n in range(1, limit - 1):
            yield vodlib.safe_name("%s (coax%s)" % (wanted, "" if n == 1 else " %d" % n))

    def _remove_library(self, settings, name):
        self._call(settings, "DELETE", "/Library/VirtualFolders", params={"name": name, "refreshLibrary": "false"},
                   timeout=LIBRARY_TIMEOUT)

    # -- files ------------------------------------------------------------------------------------------------------
    def _existing(self, folder):
        out = {}
        for here, _dirs, names in os.walk(folder):
            for name in names:
                if name.endswith(".strm"):
                    full = os.path.join(here, name)
                    out[os.path.relpath(full, folder).replace(os.sep, "/")] = full
        return out

    @staticmethod
    def _prune_dirs(folder):
        """Remove the empty folders under folder, and folder itself when it is empty."""
        for here in sorted((w[0] for w in os.walk(folder)), key=len, reverse=True):
            try:
                if not os.listdir(here):
                    os.rmdir(here)
            except OSError:
                pass

    def _write_folder(self, folder, files, kept=()):
        """Make one folder hold exactly these .strm files (other files are left alone, and so are the .strm files in
        `kept`, by lower-case path). Returns (written, deleted)."""
        existing = self._existing(folder) if os.path.isdir(folder) else {}
        written = deleted = 0
        for rel, content in files.items():
            # A surrogate in a title/id/base must not abort the whole pass (vod._write_one mirror).
            rel = re.sub("[\ud800-\udfff]", "", rel)
            content = re.sub("[\ud800-\udfff]", "", content)
            full = os.path.join(folder, *rel.split("/"))
            if rel in existing:
                try:
                    with open(full, encoding="utf-8") as handle:
                        if handle.read() == content:
                            continue
                except OSError:
                    pass
            vodlib._makedirs(os.path.dirname(full))
            tmp = full + ".tmp"
            with open(tmp, "w", encoding="utf-8") as handle:
                handle.write(content)
            try:
                os.chmod(tmp, 0o666)
            except OSError:
                pass
            os.replace(tmp, full)
            written += 1
        for rel, full in existing.items():
            if rel not in files:
                if rel.lower() in kept:
                    continue
                try:
                    os.unlink(full)
                    deleted += 1
                except OSError as exc:
                    self.log.warning(self.LABEL + ": could not remove %s: %s", rel, exc)
        if deleted:
            self._prune_dirs(folder)
        return written, deleted

    @staticmethod
    def _owner_of(full):
        """The provider id a .strm file plays from, or "" when it cannot be read."""
        try:
            with open(full, encoding="utf-8") as handle:
                return owner(handle.read(4096))
        except (OSError, UnicodeDecodeError):
            return ""

    def _kept_files(self, folder, protect):
        """The .strm files in folder of the providers in `protect`: {lower-case path: provider id}."""
        owners = ((rel, self._owner_of(full)) for rel, full in self._existing(folder).items())
        return {rel.lower(): who for rel, who in owners if who in protect}

    @staticmethod
    def _coax_base(full):
        """The Base URL in a .strm file coax wrote ("<base>/vod/<provider>/<m|e>/<id>.<ext>"), None in any other."""
        try:
            with open(full, encoding="utf-8") as handle:
                match = COAX_STRM.fullmatch(handle.read(4096).strip())
        except (OSError, UnicodeDecodeError):
            return None
        return match.group(1) if match else None

    def _drop_folder(self, folder, only=None):
        """A folder that is no longer wanted: its .strm files (those `only` accepts) and the folders they leave empty
        go."""
        deleted = 0
        if os.path.isdir(folder):
            for full in self._existing(folder).values():
                if only and not only(full):
                    continue
                try:
                    os.unlink(full)
                    deleted += 1
                except OSError as exc:
                    self.log.warning(self.LABEL + ": could not remove %s: %s", full, exc)
            self._prune_dirs(folder)
        return deleted

    # -- sync -------------------------------------------------------------------------------------------------------
    def sync(self):
        """Bring the folder and the libraries up to date. Never raises."""
        with self._lock:
            started = time.time()
            try:
                self._sync()
                self.state.update(error="", last_sync=started)
            except Exception as exc:  # noqa: BLE001 - a Jellyfin sync must never take coax down
                message = str(exc)
                self.log.warning(self.LABEL + " sync failed: %s", message)
                self.state.update(error=message, last_try=started)
            finally:
                self.running = ""
                try:
                    self._save()
                except OSError as exc:
                    self.log.warning(self.LABEL + ": could not save its state: %s", exc)

    def _sync(self):
        from app.providers import vod as vodcat
        cfg = self.store.get()
        settings = cfg.get(self.DEST) or {}
        if not settings.get("enabled"):
            return   # switched off is a pause: the files and libraries stay as they are
        base = ((cfg.get("server") or {}).get("base_url") or "").strip().rstrip("/")
        if not base:
            raise JellyfinError("set coax's Base URL in Settings first: the .strm files point at it")
        root = settings.get("folder") or ""
        if not os.path.isdir(root):
            raise JellyfinError("the %s folder %s is not mounted into coax (%s in the compose .env)"
                                % (self.LABEL, root, self.FOLDER_ENV))
        if not os.access(root, os.W_OK | os.X_OK):
            raise JellyfinError("coax cannot write to the %s folder %s (uid 1000 needs write access)"
                                % (self.LABEL, root))
        self._server_root(settings)
        self.state.pop("continue_at", None)
        self.state.pop("series_left", None)
        providers = cfg.get("providers") or []
        paused = {p["id"] for p in providers if p.get("enabled", True) is False}
        unread = set()   # providers whose catalog cannot be read now: their files stay as they are
        empty = {kind: set() for kind in KIND_NAMES}   # providers with one list empty or missing: that kind's stay
        still_on = set()   # kinds still chosen for Jellyfin: by an Add all or a hand-pick
        names = self._names()
        planned = {}   # folder name -> (None, kind, None, files)
        plans = {}     # provider id -> plan(), of the providers read in this sync
        pids = {p["id"] for p in providers}
        spent, left = 0.0, 0
        for provider in providers:
            pid = provider["id"]
            if pid in paused:
                continue
            self._stamps[pid] = self._stamp(pid)
            vod = vodcat.load(pid) or {}
            still_on.update(entry[1] for entry in _chosen_groups(provider, vod, self.DEST))
            if not (vod.get("movies") or vod.get("series")):
                # A missing or empty catalog never removes anything (Jellyfin would lose the watch history).
                unread.add(pid)
                continue
            for kind in KIND_NAMES:
                if not vod.get(kind):
                    empty[kind].add(pid)
            shows = wanted_shows(provider, vod, self.DEST)
            info = {}
            episodes = vodcat.episodes_for(provider, shows, fetch=False, info=info) if shows else {}
            behind = info.get("left") or 0   # shows whose episode list is not read (or is out of date)
            self._publish(root, base, names, provider, vod, episodes, planned, plans, pids, empty)
            # Then those episode lists, in batches, each written as soon as it is read. Never while the Channels
            # DVR sync is reading this provider's: the panel gets one reader at a time.
            while behind and spent < EPISODE_BUDGET and not self._stop.is_set() and not self.busy(pid) \
                    and (self.store.get().get(self.DEST) or {}).get("enabled"):   # switched off: stop reading
                started = time.monotonic()
                self.running = "reading episodes for %s (%s)" % (self.LABEL, provider.get("name") or pid)
                info = {}
                episodes = vodcat.episodes_for(provider, shows, max_fetch=BATCH_SERIES, info=info,
                                               deadline=started + min(BATCH_SECONDS, EPISODE_BUDGET - spent))
                spent += time.monotonic() - started
                behind = info.get("left") or 0
                if info.get("fetched"):
                    self._publish(root, base, names, provider, vod, episodes, planned, plans, pids, empty, ("series",))
                if info.get("throttled") or not info.get("fetched"):
                    break
            left += behind
        # A Movies or TV Shows folder with nothing to write right now stays while something is still chosen for it
        # (its episode lists not read, the panel briefly empty) or while it may hold files of a provider not read in
        # this sync: removing its library would lose Jellyfin's watch history. A group folder coax made before the
        # two stays only while its provider is switched off or its list of that kind unread (its titles are not in
        # the two yet). Every other folder coax made and no longer plans goes, with its library.
        keep = set()
        for name, entry in self.state["folders"].items():
            if name in planned:
                continue
            not_read = paused | unread | empty.get(entry.get("kind"), set())
            if entry.get("group") is not None:   # a group folder from before Movies and TV Shows
                if entry.get("provider") in not_read:
                    keep.add(name)
            elif entry.get("kind") in still_on or not_read:
                keep.add(name)
        self._finish(settings, root, planned, keep, library_names(planned))
        self.state["files"] = sum(entry.get("files") or 0 for entry in self.state["folders"].values())
        if left:
            self.state.update(continue_at=time.time() + CONTINUE_AFTER, series_left=left)
            self.log.info(self.LABEL + ": %d series still to read; the next batch in %d minutes", left, CONTINUE_AFTER // 60)
        self._refresh_if_due(settings)

    def _names(self):
        """The folder name each (provider id, kind, group) was given, as recorded: Movies and TV Shows are (None,
        kind, None), and keep their folder (and so their library) for good."""
        names = {}
        for name, entry in sorted(self.state["folders"].items()):
            names.setdefault((entry.get("provider"), entry.get("kind"), entry.get("group")), name)
        return names

    def _name(self, root, names, kind):
        """The Movies or TV Shows folder: its recorded name, else a new one that no folder or library coax keeps has
        (case aside) and that is not a folder of someone else's in coax's folder already."""
        key = (None, kind, None)
        if key not in names:
            used = {n.lower() for n in names.values()} | {n.lower() for n in self.state["folders"]} | \
                {str(e.get("folder") or "").lower() for e in self.state["libraries"].values()}
            used |= {n.lower() for n in os.listdir(root)}   # someone else's folder, whatever the file system's case
            extras = itertools.chain(("", " (coax)"), (" (coax %d)" % n for n in itertools.count(2)))
            names[key] = next(c for c in (vodlib.safe_name(KIND_NAMES[kind] + extra) for extra in extras)
                              if c.lower() not in used)
        return names[key]

    def _publish(self, root, base, names, provider, vod, episodes, planned, plans, pids, empty,
                 kinds=("movies", "series")):
        """Write the Movies and TV Shows folders (those in `kinds`) as known now, with this provider's plan. Files of
        a configured provider not planned yet in this sync (switched off, its catalog unread, or still to come), or
        with that kind's list empty, stay and are never overwritten."""
        pid = provider["id"]
        self.running = "writing files for %s (%s)" % (self.LABEL, provider.get("name") or pid)
        plans[pid] = plan(provider, vod, episodes, base, self.DEST)
        kept = {}
        for kind in kinds:
            protect = (pids - set(plans)) | empty[kind]
            if protect and (None, kind, None) in names:
                kept[kind] = self._kept_files(os.path.join(root, names[(None, kind, None)]), protect)
        merged = merge(plans, kept)
        written = deleted = 0
        for kind in kinds:
            b = merged.get(kind)
            if not b or not b["files"]:
                continue   # nothing to write now: _sync keeps the folder while something is still chosen for it
            name = self._name(root, names, kind)
            folder = os.path.join(root, name)
            if not _inside(root, folder) or \
                    os.path.normpath(folder) == os.path.normpath(root):
                continue
            # Recorded before writing: a crash halfway still leaves a folder coax knows is its own.
            entry = self.state["folders"].setdefault(name, {})
            entry.update(provider=None, kind=kind, group=None)
            self._save()
            w, d = self._write_folder(folder, b["files"], kept.get(kind) or ())
            written, deleted = written + w, deleted + d
            entry.update(files=len(b["files"]), titles=b["titles"], waiting=b["waiting"])
            planned[name] = (None, kind, None, b["files"])
        if written or deleted:
            self.state["refresh_due"] = True
            self.log.info(self.LABEL + " provider %s: %d files written, %d removed", pid, written, deleted)
        self._save()

    def _finish(self, settings, root, planned, keep, labels=None):
        """Libraries for the planned folders, then the folders no longer planned go. The folders go even when
        Jellyfin cannot be reached: their libraries are removed on a later sync (coax keeps them listed)."""
        try:
            self._sync_libraries(settings, planned, keep, labels)
        finally:
            for name in [n for n in self.state["folders"] if n not in planned and n not in keep]:
                folder = os.path.join(root, name)
                if _inside(root, folder) and os.path.normpath(folder) != os.path.normpath(root):
                    if self._drop_folder(folder):
                        self.state["refresh_due"] = True
                        self.log.info(self.LABEL + ": folder %s removed", name)
                self.state["folders"].pop(name, None)
            self._save()

    def _sync_libraries(self, settings, planned, keep, labels=None):
        self.running = "updating %s's libraries" % self.LABEL
        jroot = self._server_root(settings)
        libraries = self._libraries(settings)
        mine = self.state["libraries"]   # library name -> {"folder", "path", "kind", "provider", "group"}
        # Libraries coax made whose folder is no longer planned: removed, only while every path is under
        # jellyfin_folder, or at the path coax gave it (a library the user pointed elsewhere since is theirs now).
        for name, entry in list(mine.items()):
            if entry.get("folder") in planned or entry.get("folder") in keep:
                continue
            there = libraries.get(name)
            if there is not None:
                if there["paths"] and all(_inside(jroot, p) or p == entry.get("path") for p in there["paths"]):
                    self._remove_library(settings, name)
                    libraries.pop(name)
                    self.state["refresh_due"] = True
                    self.log.info(self.LABEL + ": library %s removed", name)
                else:
                    self.log.warning(self.LABEL + ": library %s no longer points only inside %s; left as it is", name, jroot)
            mine.pop(name)
            self._save()
        labels = labels or {}
        for name, (pid, kind, group, _files) in sorted(planned.items()):
            path = jroot + "/" + name
            wanted = labels.get(name) or name
            ours = [lib for lib, entry in mine.items() if entry.get("folder") == name]
            there = [lib for lib in ours if lib in libraries]
            if there:
                lib = there[0]   # made before and still there
                old, paths = mine[lib].get("path") or path, libraries[lib]["paths"]
                if old != path and paths and set(paths) <= {old, path}:
                    # The folder as Jellyfin sees it changed in Settings: the library follows it (its watch history
                    # stays), the new path added before the old one goes.
                    if path not in paths:
                        self._add_library_path(settings, lib, path)
                    if old in paths:
                        self._remove_library_path(settings, lib, old)
                    libraries[lib]["paths"] = [path]
                    mine[lib]["path"] = path
                    self.state["refresh_due"] = True
                    self.log.info(self.LABEL + ": library %s moved to %s", lib, path)
                    self._save()
                if lib != wanted and wanted not in libraries and libraries[lib]["paths"] == [path]:
                    # Its plain name is free again: the library that held it is gone (the user's, or a group
                    # library coax made before Movies and TV Shows, say one named for a group called Movies).
                    self._rename_library(settings, lib, wanted)
                    libraries[wanted] = libraries.pop(lib)
                    mine[wanted] = dict(mine.pop(lib), path=path)
                    self.state["refresh_due"] = True
                    self.log.info(self.LABEL + ": library %s renamed %s", lib, wanted)
                    self._save()
                continue
            for lib in ours:
                mine.pop(lib)   # deleted in Jellyfin while titles still go there: made again
            covering = [lib for lib, there in libraries.items() if path in there["paths"]]
            if covering and not any(lib in covering and libraries[lib]["paths"] == [path]
                                    for lib in self._candidates(wanted, kind, 3)):
                continue   # a library of the user's already reads this folder: it is theirs, never touched
            taken = {lib for lib, entry in mine.items() if entry.get("folder") != name}
            # Jellyfin keeps one library per name (its folder on disk is named after it): beside a library of the
            # user's with that name, coax's gets a suffix.
            lib = next(c for c in self._candidates(wanted, kind) if c not in taken and
                       (c not in libraries or libraries[c]["paths"] == [path]))
            if lib not in libraries:
                self._add_library(settings, lib, kind, path)
                self.state["refresh_due"] = True
                self.log.info(self.LABEL + ": library %s made (%s)", lib, path)
            mine[lib] = {"folder": name, "path": path, "kind": kind, "provider": pid, "group": group}
            self._save()

    def _refresh_if_due(self, settings, now=None):
        """Ask Jellyfin to scan after changes, at most every REFRESH_EVERY seconds (a later tick does it when it
        is too soon). True when it asked."""
        now = time.time() if now is None else now
        if not self.state.get("refresh_due") or now - (self.state.get("last_refresh") or 0) < REFRESH_EVERY:
            return False
        self._call(settings, "POST", "/Library/Refresh")
        self.state.update(refresh_due=False, last_refresh=now)
        self._save()
        return True

    def _server_root(self, settings):
        """jellyfin_folder, without a trailing slash. Empty or "/" is refused: every path on the server would count as
        inside coax's folder."""
        jroot = (settings.get(self.server_folder) or "").strip().rstrip("/")
        if not jroot:
            raise JellyfinError("set the %s folder (as %s sees it) to a folder of its own, not empty or /"
                                % (self.LABEL, self.LABEL))
        return jroot

    def _lost_folders(self, root, base):
        """Direct subfolders of root that are coax's by their content: every .strm file in them holds coax's address
        at this Base URL."""
        out = set()
        for entry in os.listdir(root):
            full = os.path.join(root, entry)
            if os.path.isdir(full) and not os.path.islink(full):
                files = self._existing(full).values()
                if files and all(self._coax_base(f) == base for f in files):
                    out.add(entry)
        return out

    def remove_all(self):
        """Take coax out of Jellyfin (Settings, with Jellyfin switched off). Only what coax made goes: the libraries
        coax recorded (while every path is still a folder of coax's or the path coax gave it), then the .strm files
        holding coax's address in coax's folders and the folders they leave empty. If that record is lost, coax's
        folders are the direct subfolders whose every .strm file holds coax's address at its Base URL, and its
        libraries are those with coax's own names (Movies, TV Shows) whose every path is one of those folders. Any
        other library or file, in Jellyfin or in the folder, stays. Returns {"libraries": [names], "folder_cleared":
        bool}; raises JellyfinError when Jellyfin cannot be asked (the files then stay, so a later try still finds
        which libraries are coax's)."""
        with self._lock:
            cfg = self.store.get()
            settings = cfg.get(self.DEST) or {}
            jroot = self._server_root(settings)
            root = settings.get("folder") or ""
            usable = bool(root) and os.path.isdir(root) and os.path.normpath(root) != "/"
            mine = self.state["libraries"]
            folders = set(self.state["folders"])
            lost = not folders and not mine
            if lost and usable:
                base = ((cfg.get("server") or {}).get("base_url") or "").strip().rstrip("/")
                folders = self._lost_folders(root, base)
            ours = {posixpath.join(jroot, name) for name in folders}
            own_names = {c for kind, name in KIND_NAMES.items() for c in self._candidates(name, kind)}
            removed = []
            for name, there in self._libraries(settings).items():
                paths = [p.rstrip("/") for p in there["paths"]]
                allowed = ours | {(mine.get(name) or {}).get("path")}
                if paths and all(p in allowed for p in paths) and (name in mine or (lost and name in own_names)):
                    self._remove_library(settings, name)
                    removed.append(name)
                    self.log.info(self.LABEL + ": library %s removed (coax taken out of %s)", name, self.LABEL)
            cleared = True
            if usable:
                for name in folders:
                    folder = os.path.join(root, name)
                    if _inside(root, folder) and os.path.normpath(folder) != os.path.normpath(root):
                        self._drop_folder(folder, self._coax_base)
                try:
                    os.remove(os.path.join(root, CHECK_FILE))
                except OSError:
                    pass
                cleared = not any(self._coax_base(full) for name in folders
                                  for full in self._existing(os.path.join(root, name)).values())
            self.state.update(folders={}, libraries={}, files=0, refresh_due=False, error="")
            self._save()
            return {"libraries": sorted(removed), "folder_cleared": cleared}

    # -- schedule ---------------------------------------------------------------------------------------------------
    @staticmethod
    def _stamp(pid):
        from app.providers import vod as vodcat
        try:
            st = os.stat(vodcat.cache_path(pid))
            return (st.st_mtime, st.st_size)
        except OSError:
            return None

    def request(self):
        """Sync soon (Save, Add all, Sync now, a provider refresh)."""
        self._wanted = True
        self._wake.set()

    def on_config(self, old, new):
        """Config listener: a change to the Jellyfin settings or to what goes there starts a sync."""
        def part(cfg):
            cfg = cfg or {}
            return (cfg.get(self.DEST), (cfg.get("server") or {}).get("base_url"),
                    [(p.get("id"), p.get("name"), p.get("enabled", True)) +
                     tuple((p.get("vod") or {}).get(k) for k in ("movies", "series", self.DEST + "_all",
                                                                 self.DEST + "_picks"))
                     for p in cfg.get("providers") or []])
        if part(old) != part(new):
            self.request()

    def _due(self):
        """"sync", "scan" (only Jellyfin's scan is owed) or "" (nothing to do)."""
        cfg = self.store.get()
        if not (cfg.get(self.DEST) or {}).get("enabled"):
            return ""
        now = time.time()
        last_try, last_sync = self.state.get("last_try") or 0, self.state.get("last_sync") or 0
        if last_try > last_sync and now - last_try < 600:
            return ""   # failed a moment ago: try again in a while
        if self.state.get("continue_at") and now >= self.state["continue_at"]:
            return "sync"   # episode lists still to read
        for p in cfg.get("providers") or []:
            if p.get("enabled", True) is not False and self._stamp(p["id"]) != self._stamps.get(p["id"], False):
                return "sync"   # the provider's movie and series list was read again (or never seen here)
        if now - max(last_sync, last_try) >= DAILY:
            return "sync"   # new episodes of shows already there
        return "scan" if self.state.get("refresh_due") else ""

    def run_once(self):
        wanted, self._wanted = self._wanted, False
        due = "sync" if wanted else self._due()
        if due == "sync":
            self.sync()
        elif due == "scan":
            try:
                self._refresh_if_due(self.store.get().get(self.DEST) or {})
            except JellyfinError as exc:
                self.state.update(error=str(exc), last_try=time.time())

    def start(self):
        def loop():
            while not self._stop.is_set():
                try:
                    self.run_once()
                except Exception:  # noqa: BLE001
                    self.log.exception(self.LABEL + " pass failed")
                self._wake.wait(TICK_SECONDS)
                self._wake.clear()
        self._thread = threading.Thread(target=loop, name=self.DEST, daemon=True)
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._wake.set()

    # -- status -----------------------------------------------------------------------------------------------------
    def reachable(self, settings):
        """(True, {"name", "version"}) or (False, why), from GET /System/Info, reused for STATUS_SECONDS."""
        key = (settings.get("url"), self._token(settings))
        when, seen, answer = self._reach
        if seen == key and time.monotonic() - when < STATUS_SECONDS:
            return answer
        try:
            info = self._call(settings, "GET", "/System/Info", timeout=5) or {}
            answer = (True, {"name": info.get("ServerName") or "", "version": info.get("Version") or ""})
        except JellyfinError as exc:
            answer = (False, str(exc))
        self._reach = (time.monotonic(), key, answer)
        return answer

    def status(self):
        settings = self.store.get().get(self.DEST) or {}
        libraries = dict(self.state["libraries"])   # a copy: the sync thread changes it meanwhile
        folders = dict(self.state["folders"])
        out = {"enabled": bool(settings.get("enabled")), "reachable": False, "server": None, "message": "",
               "running": self.running or None, "files": self.state.get("files") or 0,
               "last_sync": _iso(self.state.get("last_sync")), "error": self.state.get("error") or "",
               "series_left": self.state.get("series_left") or 0, "scan_due": bool(self.state.get("refresh_due")),
               "libraries": sorted(({"name": name, "path": info.get("path") or "", "kind": info.get("kind") or "",
                                     "titles": (folders.get(info.get("folder")) or {}).get("titles") or 0}
                                    for name, info in libraries.items()),
                                   key=lambda x: (x["kind"] != "movies", x["name"].lower()))}
        out["signed_in"] = settings.get("user") or "" if settings.get("token") else ""
        if settings.get("url") and self._token(settings):
            ok, detail = self.reachable(settings)
            out["reachable"] = ok
            if ok:
                out["server"] = detail
            else:
                out["message"] = detail
        else:
            out["message"] = self.NO_KEY
        return out

    # -- sign-in and folder check ----------------------------------------------------------------------------
    @staticmethod
    def _token(settings):
        return token_of(settings)

    @staticmethod
    def access_token(settings):
        """Public token accessor for routes (the credential provisioning would use)."""
        return token_of(settings)

    def live_recorded_ids(self, cfg, lineup_id):
        """Public whole-record (tuner_id, guide_id) accessor for routes (see _live_recorded)."""
        return self._live_recorded(cfg, lineup_id)

    def device_id(self):
        """This install's DeviceId for Jellyfin, made once and kept in the state file."""
        if not str(self.state.get("device_id") or "").strip():
            self.state["device_id"] = uuid.uuid4().hex
            try:
                self._save()
            except OSError as exc:
                self.log.warning(self.LABEL + ": could not save its state: %s", exc)
        return str(self.state["device_id"]).strip()

    def quick_connect(self, url):
        """Start a Quick Connect sign-in at url: {"id", "code"}; the user enters the code in a Jellyfin app (or
        the web page's Quick Connect) and coax polls with the id."""
        url = (url or "").strip().rstrip("/")
        if not url:
            raise JellyfinError("enter Jellyfin's address first, like http://192.168.1.50:8096")
        # Baseline BEFORE the Initiate call: reading it after would adopt a key saved
        # concurrently with the initiate as the baseline, and completion would clear it.
        _jf0 = self.store.get().get("jellyfin") or {}
        api_key_at_start = _jf0.get("api_key") or ""
        token_at_start = _jf0.get("token") or ""
        url_at_start = str(_jf0.get("url") or "").strip().rstrip("/")
        answer = self._call({"url": url}, "POST", "/QuickConnect/Initiate", timeout=10)
        if not isinstance(answer, dict) or not answer.get("Secret") or not answer.get("Code"):
            raise JellyfinError("Jellyfin did not start Quick Connect: turn it on in Dashboard, General")
        now = time.monotonic()
        with self._lock_qc:
            for key in [k for k, v in self._qc.items() if now - v["started"] > QC_SECONDS]:
                self._qc.pop(key)
            sid = uuid.uuid4().hex
            self._qc[sid] = {"url": url, "secret": answer["Secret"], "code": str(answer["Code"]),
                             "started": now,
                             # What completion must not clobber: a url/key saved after this
                             # sign-in started (see keep() in quick_connect_poll).
                             "api_key_at_start": api_key_at_start, "token_at_start": token_at_start,
                             "url_at_start": url_at_start}
        return {"id": sid, "code": str(answer["Code"])}

    def quick_connect_poll(self, sid):
        """{"state": "waiting"|"done"|"error", "message", "user"}. Once approved, the token is kept in the Jellyfin
        settings with the address, and used in place of an API key."""
        with self._lock_qc:
            entry = self._qc.get(sid)
        if entry is None or time.monotonic() - entry["started"] > QC_SECONDS:
            return {"state": "error", "message": "the Quick Connect code expired; press Connect again"}
        settings = {"url": entry["url"]}
        try:
            answer = self._call(settings, "GET", "/QuickConnect/Connect", params={"Secret": entry["secret"]},
                                timeout=10) or {}
            if not answer.get("Authenticated"):
                return {"state": "waiting", "code": entry["code"], "message": ""}
            auth = self._call(settings, "POST", "/Users/AuthenticateWithQuickConnect",
                              body={"Secret": entry["secret"]}, timeout=10) or {}
        except JellyfinError as exc:
            return {"state": "error", "message": str(exc)}
        with self._lock_qc:
            self._qc.pop(sid, None)
        token, user = auth.get("AccessToken") or "", auth.get("User") or {}
        if not token:
            return {"state": "error", "message": "Jellyfin approved the code but sent no access token"}
        if not (user.get("Policy") or {}).get("IsAdministrator"):
            self._logout(entry["url"], token)
            return {"state": "error", "message": "%s is not a Jellyfin administrator: coax makes libraries, so an "
                    "administrator must approve the code" % (user.get("Name") or "This user")}

        superseded = []

        def keep(cfg):
            jellyfin = cfg.setdefault("jellyfin", {})
            # Compare-and-swap against settings saved after this sign-in started: a
            # different server URL (non-empty) or a changed API key wins — applying this
            # completion would clobber them with the older sign-in's server and clear
            # the newer key. (An unsaved draft url is not in cfg yet: empty stored url
            # still applies, as before.)
            stored_url = str(jellyfin.get("url") or "").strip().rstrip("/")
            if (stored_url and stored_url != entry["url"].strip().rstrip("/") and
                    stored_url != entry.get("url_at_start", "")) or \
                    (jellyfin.get("api_key") or "") != entry.get("api_key_at_start", "") or \
                    (jellyfin.get("token") or "") != entry.get("token_at_start", ""):
                superseded.append(True)
                return
            # The fresh Quick Connect sign-in is now the credential: clear any saved API
            # key, which token_of would otherwise prefer over this token forever.
            jellyfin.update(url=entry["url"], token=token, user=user.get("Name") or "", api_key="")
        try:
            self.store.update(keep)
            if superseded:
                # The authenticated session we are not keeping must not be orphaned
                # admin-capable on the server: end it, like the non-admin path above.
                self._logout(entry["url"], token)
                self.log.info(self.LABEL + ": Quick Connect finished but the settings changed meanwhile; kept the saved settings")
                return {"state": "error", "message": "the settings changed while connecting, so the sign-in was not saved; press Connect again if needed"}
        except Exception as exc:  # noqa: BLE001 - a config that will not save is an answer for the page
            self._logout(entry["url"], token)
            self.log.warning(self.LABEL + ": could not keep the Quick Connect token: %s", exc)
            return {"state": "error", "message": "could not save the sign-in: %s" % exc}
        self._reach = (0.0, None, None)
        self.log.info(self.LABEL + ": connected with Quick Connect as %s", user.get("Name") or "?")
        return {"state": "done", "message": "", "user": user.get("Name") or ""}

    def _logout(self, url, token):
        try:
            self._call({"url": url, "token": token}, "POST", "/Sessions/Logout", timeout=5)
        except JellyfinError as exc:
            self.log.info(self.LABEL + ": sign-out failed: %s", exc)

    def disconnect(self):
        """Forget the Quick Connect token (Jellyfin is asked to end that session too). An API key stays."""
        settings = dict(self.store.get().get("jellyfin") or {})
        if settings.get("token"):
            self._logout(settings.get("url"), settings["token"])

        def forget(cfg):
            jellyfin = cfg.setdefault("jellyfin", {})
            # Clear only the session that was logged out: a Quick Connect sign-in landing
            # during the logout call writes a newer token, and blindly clearing here
            # would silently undo it (and force both outputs off under it).
            if (jellyfin.get("token") or "") == (settings.get("token") or ""):
                jellyfin.update(token="", user="")
            if not (jellyfin.get("token") or "").strip() and not (jellyfin.get("api_key") or "").strip():
                # Nothing left to call Jellyfin with: pause both, or validation rightly
                # refuses a live-only setup with no credential at all (and the token
                # would survive the failed save, pointing at a logged-out session).
                jellyfin["enabled"] = False
                jellyfin["live_enabled"] = False
        self.store.update(forget)
        self._reach = (0.0, None, None)
        return {"disconnected": True}

    def check_folder(self, settings=None):
        """Write coax-check.txt into coax's folder and ask Jellyfin whether it sees it in jellyfin_folder (GET
        /Environment/DirectoryContents, an administrator call), then delete it. {"ok", "message"}."""
        settings = settings or self.store.get().get(self.DEST) or {}
        folder, jpath = settings.get("folder") or "", settings.get(self.server_folder) or ""
        if not settings.get("url") or not self._token(settings):
            return {"ok": False, "message": self.NO_KEY}
        try:
            self._server_root(settings)
        except JellyfinError as exc:
            return {"ok": False, "message": str(exc)}
        if not os.path.isdir(folder):
            return {"ok": False, "message": "the folder %s is not mounted into coax (%s in the compose .env)"
                    % (folder, self.FOLDER_ENV)}
        name = CHECK_FILE
        full = os.path.join(folder, name)
        try:
            with open(full, "w", encoding="utf-8") as handle:
                handle.write("coax folder check: %s should see this file in %s\n" % (self.LABEL, jpath))
        except OSError as exc:
            return {"ok": False, "message": "coax cannot write to %s (%s)" % (folder, exc.strerror or exc)}
        try:
            listing = self._call(settings, "GET", "/Environment/DirectoryContents",
                                 params={"path": jpath, "includeFiles": "true", "includeDirectories": "false"},
                                 timeout=10)
        except JellyfinError as exc:
            return {"ok": False, "message": "%s could not list %s: %s" % (self.LABEL, jpath, exc)}
        finally:
            try:
                os.unlink(full)
            except OSError:
                pass
        names = {str(item.get("Name") or os.path.basename(str(item.get("Path") or "")))
                 for item in listing or [] if isinstance(item, dict)}
        if name in names:
            return {"ok": True, "message": "%s sees coax's folder %s as %s." % (self.LABEL, folder, jpath)}
        return {"ok": False, "message": "coax wrote %s into %s, but %s does not see it in %s: both must be the "
                "same folder (check the mounts of both containers)" % (name, folder, self.LABEL, jpath)}


def token_of(settings):
    """The token coax calls Jellyfin with: the API key when one is saved (it carries the
    admin rights provisioning needs), else the Quick Connect token. Preferring the key
    means pasting one actually replaces a saved token that lacks those rights. Each
    candidate is stripped before selection: a whitespace-only key must not shadow a
    valid saved token by selecting-then-emptying."""
    return (settings.get("api_key") or "").strip() or (settings.get("token") or "").strip()


def _version():
    from app import VERSION
    return VERSION


def _find_live_lineup(cfg, lineup_id, missing_ok=False):
    """The lineup dict for lineup_id (mirror of channels_dvr._find_lineup)."""
    if not isinstance(lineup_id, str):
        lineup_id = str(lineup_id)
    for lineup in cfg.get("lineups") or []:
        if str(lineup.get("id")) == lineup_id:
            return lineup
    if missing_ok:
        return None
    raise JellyfinError("unknown lineup %s" % lineup_id, 404)


def _live_urls(cfg, lineup_id):
    """(<base>/livetv/<id>.m3u, <base>/livetv/<id>.xml); JellyfinError 400 without a Base URL."""
    base = ((cfg.get("server") or {}).get("base_url") or "").strip().rstrip("/")
    if not base:
        raise JellyfinError("set coax's Base URL in Settings first: the live tuner and guide point at it", 400)
    return "%s/livetv/%s.m3u" % (base, lineup_id), "%s/livetv/%s.xml" % (base, lineup_id)


def _dest_identity(settings):
    """The destination server's identity for live-TV records: its normalized URL. Ids recorded
    against another URL are not trusted on this server."""
    return (str((settings or {}).get("url") or "")).strip().rstrip("/")


def _iso(when):
    if isinstance(when, bool) or not isinstance(when, (int, float)) or not (0 < when <= 4102444800):
        return None
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when))


def _num(value):
    try:
        got = float(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return got if math.isfinite(got) else 0.0


def _str_or_empty(value):
    return value.strip() if isinstance(value, str) else ""
