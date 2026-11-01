"""Video on demand in Jellyfin: the provider's movies and series as .strm files in a folder Jellyfin reads.

Jellyfin plays a ".strm" file (a text file holding one video address) as a regular library item, and it looks every
title up itself (its own TMDB and TVDB access), so coax only writes the files and manages the libraries:

  <folder>/<Provider - Group>/<Title (Year)>/<Title (Year)>.strm
  <folder>/<Provider - Group>/<Show (Year)>/Season 01/<Show (Year)> - S01E02.strm

One folder, and one Jellyfin library, per group that has something chosen for Jellyfin (its Add all switch, or a
hand-pick in it): a title in several such groups is in each of their folders. A second copy of a movie in one group
is a second version of the same title ("<Title (Year)> - 4K.strm" beside "<Title (Year)>.strm"), which Jellyfin
offers as a version choice. A second show with the same name in one group is left out (its episode files would
collide). Each file holds coax's own address (<Base URL>/vod/<provider>/<m|e>/<id>.<ext>), never the provider's: the
login stays out of Jellyfin, and every play goes through coax, which holds a line slot for it (app/vodproxy.py).

`folder` is where coax writes (mounted into coax); `jellyfin_folder` is the same folder as Jellyfin sees it, which is
what its libraries point at. Libraries are made through Jellyfin's API with the API key from Settings (POST
/Library/VirtualFolders), with chapter images and trickplay off: both make Jellyfin read every video through, and
each read would hold a provider line for the length of the movie. A group turned off loses its files and its library.
coax only ever removes what it made: the group folders and libraries it keeps in <data>/cache/jellyfin-state.json,
and only libraries whose every path is under jellyfin_folder (or is the path coax gave it). Inside its group folders
it removes only .strm files. A group keeps the folder name it was given; when jellyfin_folder changes, its library
moves to the new path and keeps its watch history.

A sync runs on Save, Add all, Sync now, a provider refresh and when a provider's movie and series list changes, in
its own thread. Episode lists are read the way the Channels DVR sync reads them (app/providers/vod.py episodes_for,
the same cache): a budget of calls per sync, and none while the Channels DVR sync of that provider is reading, so the
panel never gets two readers at once. After changes, Jellyfin is asked to scan (POST /Library/Refresh), at most every
few minutes.
"""

import itertools
import json
import logging
import os
import posixpath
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
CHECK_FILE = "coax-check.txt"


class JellyfinError(Exception):
    """Jellyfin (or Emby) could not be reached or refused a call; the message is meant for the Status line.
    `status` is the HTTP status of a refusal (None when the server was not reached)."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def group_folder(provider, group):
    """The folder (and library) name of one provider group: "<Provider> - <Group>"."""
    from app.names import clean_name
    return vodlib.safe_name("%s - %s" % (provider.get("name") or provider.get("id"), clean_name(group)))


def library_names(cfg, planned):
    """The Jellyfin library name of each planned folder ({folder: name}): the group's clean name as the On demand
    page shows it, with the provider's in front only when more than one provider sends groups to Jellyfin (the
    rule of Plex's sections). Folder names keep the provider."""
    from app.names import clean_name
    providers = {p.get("id"): p for p in cfg.get("providers") or []}
    several = len({entry[0] for entry in planned.values()}) > 1
    out = {}
    for folder, (pid, _kind, group, _files) in planned.items():
        provider = providers.get(pid) or {"id": pid}
        out[folder] = vodlib.safe_name(vodlib.group_label(provider, group) if several else clean_name(group))
    return out


def _show_name(show):
    from app.providers import vod as vodcat
    title, year = vodcat.title_year(show.get("name"), show.get("year") or str(vodlib._year(show.get("release")) or ""))
    return vodlib.safe_name("%s (%s)" % (title, year) if year else title)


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
    """Every file Jellyfin (or Emby, `dest`) should have for one provider: {(kind, group): {"files": {path inside
    the group folder: content}, "titles": n, "waiting": shows whose episodes are not read yet}}, kind "movies" or
    "series"."""
    from app.providers import vod as vodcat
    pid = provider["id"]
    avail_m, avail_s = (set(g) for g in vodlib.selected(provider))
    all_m, all_s = vodlib.server_all(provider, dest)
    pick_m, pick_s = vodlib.server_picks(provider, dest)
    out = {}

    def groups_of(item, avail, everything, picked):
        """An Add all group carries a title; a hand-pick goes into every available group that lists it."""
        return [g for g in dict.fromkeys(item.get("groups") or []) if g in everything or (picked and g in avail)]

    def bucket(kind, group):
        return out.setdefault((kind, group), {"files": {}, "titles": 0, "waiting": 0, "names": set()})

    for movie in vod.get("movies") or []:
        if movie.get("id") is None:
            continue
        groups = groups_of(movie, avail_m, all_m, str(movie["id"]) in pick_m)
        if not groups:
            continue
        title, year = vodcat.title_year(movie.get("name"), movie.get("year"))
        name = vodlib.safe_name("%s (%s)" % (title, year) if year else title)
        content = "%s/vod/%s/m/%s.%s\n" % (base, pid, movie["id"], movie.get("ext") or "mp4")
        for group in groups:
            b = bucket("movies", group)
            rel = "%s/%s.strm" % (name, name)
            if rel.lower() in b["names"]:
                # Another copy of a title already in this group: a version of it, labeled by its quality.
                label = vodlib.quality(movie.get("name"), movie.get("groups"))
                for n in range(1, 10000):
                    rel = "%s/%s - %s.strm" % (name, name, label if n == 1 else "%s %d" % (label, n))
                    if rel.lower() not in b["names"]:
                        break
            else:
                b["titles"] += 1
            b["names"].add(rel.lower())
            b["files"][rel] = content

    shows = sorted(vod.get("series") or [], key=lambda s: str(s.get("id")) not in pick_s)   # picks keep their name
    for show in shows:
        if show.get("id") is None:
            continue
        groups = groups_of(show, avail_s, all_s, str(show["id"]) in pick_s)
        if not groups:
            continue
        name = _show_name(show)
        eps, seen = [], set()
        for ep in sorted(episodes.get(show["id"]) or [], key=lambda e: (e.get("season") or 0, e.get("episode") or 0)):
            try:
                season, number = int(ep.get("season") or 0), int(ep.get("episode") or 0)
            except (TypeError, ValueError):
                continue
            if number <= 0 or (season, number) in seen or ep.get("id") is None:
                continue
            seen.add((season, number))
            eps.append(("%s/Season %02d/%s - S%02dE%02d.strm" % (name, season, name, season, number),
                        "%s/vod/%s/e/%s.%s\n" % (base, pid, ep["id"], ep.get("ext") or "mp4")))
        for group in groups:
            b = bucket("series", group)
            if not eps:
                b["waiting"] += 1
                continue
            if name.lower() in b["names"]:
                continue   # a second show with this name in the group: its episode files would collide
            b["names"].add(name.lower())
            b["titles"] += 1
            b["files"].update(eps)
    for b in out.values():
        b.pop("names")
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
    """Writes the .strm files, keeps one Jellyfin library per group, asks Jellyfin to scan. The same class serves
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
        for key in ("folders", "libraries"):
            if not isinstance(data.get(key), dict):
                data[key] = {}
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
        """Library names to try, in order: the group's own name, then with its type, then with "coax"."""
        yield wanted
        yield vodlib.safe_name("%s (%s)" % (wanted, "TV Shows" if kind == "series" else "Movies"))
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

    def _write_folder(self, folder, files):
        """Make one group folder hold exactly these .strm files (other files are left alone). Returns (written,
        deleted)."""
        existing = self._existing(folder) if os.path.isdir(folder) else {}
        written = deleted = 0
        for rel, content in files.items():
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
                try:
                    os.unlink(full)
                    deleted += 1
                except OSError as exc:
                    self.log.warning(self.LABEL + ": could not remove %s: %s", rel, exc)
        if deleted:
            self._prune_dirs(folder)
        return written, deleted

    def _drop_folder(self, folder):
        """A group folder that is no longer wanted: its .strm files and the folders they leave empty go."""
        deleted = 0
        if os.path.isdir(folder):
            for full in self._existing(folder).values():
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
        self.state.pop("continue_at", None)
        self.state.pop("series_left", None)
        providers = cfg.get("providers") or []
        paused = {p["id"] for p in providers if p.get("enabled", True) is False}
        unread = set()   # providers whose catalog cannot be read now: their folders and libraries stay as they are
        still_on = set()   # (provider id, kind, group) still chosen for Jellyfin: by Add all or a title picked in it
        names = self._names()
        planned = {}   # folder name -> (provider id, kind, group, files)
        spent, left = 0.0, 0
        for provider in providers:
            pid = provider["id"]
            if pid in paused:
                continue
            self._stamps[pid] = self._stamp(pid)
            vod = vodcat.load(pid) or {}
            still_on.update(_chosen_groups(provider, vod, self.DEST))
            if not (vod.get("movies") or vod.get("series")):
                # A missing or empty catalog never removes anything (Jellyfin would lose the watch history).
                unread.add(pid)
                continue
            shows = wanted_shows(provider, vod, self.DEST)
            info = {}
            episodes = vodcat.episodes_for(provider, shows, fetch=False, info=info) if shows else {}
            behind = info.get("left") or 0   # shows whose episode list is not read (or is out of date)
            self._publish(root, base, names, provider, vod, episodes, planned)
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
                    self._publish(root, base, names, provider, vod, episodes, planned)
                if info.get("throttled") or not info.get("fetched"):
                    break
            left += behind
        # Folders of providers switched off stay as they are (a pause), and so does a group whose Add all to Jellyfin
        # is still on but has nothing to write right now (its episode lists not read, the panel briefly empty):
        # removing its library would lose Jellyfin's watch history. Every other folder coax made and no longer
        # plans goes, with its library: a group turned off, a provider removed, picks taken out.
        # A group with a planned folder keeps only that one.
        waiting = still_on - {entry[:3] for entry in planned.values()}
        keep = {name for name, entry in self.state["folders"].items()
                if entry.get("provider") in paused | unread
                or (name not in planned and (entry.get("provider"), entry.get("kind"), entry.get("group")) in waiting)}
        self._finish(settings, root, planned, keep, library_names(cfg, planned))
        self.state["files"] = sum(entry.get("files") or 0 for entry in self.state["folders"].values())
        if left:
            self.state.update(continue_at=time.time() + CONTINUE_AFTER, series_left=left)
            self.log.info(self.LABEL + ": %d series still to read; the next batch in %d minutes", left, CONTINUE_AFTER // 60)
        self._refresh_if_due(settings)

    def _names(self):
        """The folder name each (provider id, kind, group) was given, as recorded: a group keeps its folder (and so its
        library) for good, whatever groups are made available or chosen later."""
        names = {}
        for name, entry in sorted(self.state["folders"].items()):
            names.setdefault((entry.get("provider"), entry.get("kind"), entry.get("group")), name)
        return names

    def _name(self, names, provider, kind, group):
        """The folder of one chosen group: its recorded name, else a new one that no folder or library coax keeps has
        (case aside), so a removed provider's folder is never taken over by another provider of the same name."""
        key = (provider["id"], kind, group)
        if key not in names:
            used = {n.lower() for n in names.values()} | {n.lower() for n in self.state["folders"]} | \
                {str(e.get("folder") or "").lower() for e in self.state["libraries"].values()}
            extras = itertools.chain(("", " (%s)" % ("TV Shows" if kind == "series" else "Movies"),
                                      " (%s)" % provider["id"], " (%s %s)" % (provider["id"], kind)),
                                     (" (%s %s %d)" % (provider["id"], kind, n) for n in itertools.count(2)))
            base = group_folder(provider, group)
            names[key] = next(c for c in (vodlib.safe_name(base + extra) for extra in extras) if c.lower() not in used)
        return names[key]

    def _publish(self, root, base, names, provider, vod, episodes, planned):
        """Write one provider's group folders as known now."""
        pid = provider["id"]
        self.running = "writing files for %s (%s)" % (self.LABEL, provider.get("name") or pid)
        written = deleted = 0
        for (kind, group), b in plan(provider, vod, episodes, base, self.DEST).items():
            if not b["files"]:
                continue
            name = self._name(names, provider, kind, group)
            folder = os.path.join(root, name)
            if not _inside(root, folder) or \
                    os.path.normpath(folder) == os.path.normpath(root):
                continue
            # Recorded before writing: a crash halfway still leaves a folder coax knows is its own.
            entry = self.state["folders"].setdefault(name, {})
            entry.update(provider=pid, kind=kind, group=group)
            self._save()
            w, d = self._write_folder(folder, b["files"])
            written, deleted = written + w, deleted + d
            entry.update(files=len(b["files"]), titles=b["titles"], waiting=b["waiting"])
            planned[name] = (pid, kind, group, b["files"])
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
        jroot = (settings.get(self.server_folder) or "").rstrip("/")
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
                    # Its name changed (a second provider now sends groups to Jellyfin, or one left).
                    self._rename_library(settings, lib, wanted)
                    libraries[wanted] = libraries.pop(lib)
                    mine[wanted] = dict(mine.pop(lib), path=path)
                    self.state["refresh_due"] = True
                    self.log.info(self.LABEL + ": library %s renamed %s", lib, wanted)
                    self._save()
                continue
            for lib in ours:
                mine.pop(lib)   # deleted in Jellyfin while the group is still on: made again
            covering = [lib for lib, there in libraries.items() if path in there["paths"]]
            if covering and not any(lib in covering and libraries[lib]["paths"] == [path]
                                    for lib in self._candidates(wanted, kind, 3)):
                continue   # a library of the user's already reads this folder: it is theirs, never touched
            taken = {lib for lib, entry in mine.items() if entry.get("folder") != name}
            # Jellyfin keeps one library per name (its folder on disk is named after it): a movie and a series
            # group of one name, or a library of the user's with that name, need a suffix on the second.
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

    def remove_all(self):
        """Take coax out of Jellyfin (Settings, with Jellyfin switched off). Only what coax made goes: the libraries
        coax recorded (while every path is still under jellyfin_folder), or, if that record is lost, a library whose
        every path is jellyfin_folder/<a folder of coax's holding .strm files>; then the .strm files in coax's group
        folders and the folders they leave empty. Any other library or file, in Jellyfin or in the folder, stays.
        Returns {"libraries": [names], "folder_cleared": bool}; raises JellyfinError when Jellyfin cannot be asked
        (the files then stay, so a later try still finds which libraries are coax's)."""
        with self._lock:
            settings = self.store.get().get(self.DEST) or {}
            jroot = (settings.get(self.server_folder) or "").rstrip("/")
            if not jroot:
                raise JellyfinError("set the %s folder (as %s sees it) first" % (self.LABEL, self.LABEL))
            root = settings.get("folder") or ""
            usable = bool(root) and os.path.isdir(root) and os.path.normpath(root) != "/"
            # coax's group folders: the recorded ones, plus any direct subfolder holding .strm files (a lost record)
            folders = set(self.state["folders"])
            if usable:
                for entry in os.listdir(root):
                    full = os.path.join(root, entry)
                    if os.path.isdir(full) and not os.path.islink(full) and self._existing(full):
                        folders.add(entry)
            mine = set(self.state["libraries"])
            ours = {posixpath.join(jroot, name) for name in folders}
            removed = []
            for name, there in self._libraries(settings).items():
                paths = [p.rstrip("/") for p in there["paths"]]
                if not paths or not all(_inside(jroot, p) for p in paths):
                    continue
                if name in mine or all(p in ours for p in paths):
                    self._remove_library(settings, name)
                    removed.append(name)
                    self.log.info(self.LABEL + ": library %s removed (coax taken out of %s)", name, self.LABEL)
            cleared = True
            if usable:
                for name in folders:
                    folder = os.path.join(root, name)
                    if _inside(root, folder) and os.path.normpath(folder) != os.path.normpath(root):
                        self._drop_folder(folder)
                try:
                    os.remove(os.path.join(root, CHECK_FILE))
                except OSError:
                    pass
                cleared = not any(self._existing(os.path.join(root, name)) for name in folders
                                  if os.path.isdir(os.path.join(root, name)))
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

    def device_id(self):
        """This install's DeviceId for Jellyfin, made once and kept in the state file."""
        if not self.state.get("device_id"):
            self.state["device_id"] = uuid.uuid4().hex
            try:
                self._save()
            except OSError as exc:
                self.log.warning(self.LABEL + ": could not save its state: %s", exc)
        return self.state["device_id"]

    def quick_connect(self, url):
        """Start a Quick Connect sign-in at url: {"id", "code"}; the user enters the code in a Jellyfin app (or
        the web page's Quick Connect) and coax polls with the id."""
        url = (url or "").strip().rstrip("/")
        if not url:
            raise JellyfinError("enter Jellyfin's address first, like http://192.168.1.50:8096")
        answer = self._call({"url": url}, "POST", "/QuickConnect/Initiate", timeout=10)
        if not isinstance(answer, dict) or not answer.get("Secret") or not answer.get("Code"):
            raise JellyfinError("Jellyfin did not start Quick Connect: turn it on in Dashboard, General")
        now = time.monotonic()
        with self._lock_qc:
            for key in [k for k, v in self._qc.items() if now - v["started"] > QC_SECONDS]:
                self._qc.pop(key)
            sid = uuid.uuid4().hex
            self._qc[sid] = {"url": url, "secret": answer["Secret"], "code": str(answer["Code"]), "started": now}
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

        def keep(cfg):
            jellyfin = cfg.setdefault("jellyfin", {})
            jellyfin.update(url=entry["url"], token=token, user=user.get("Name") or "")
        try:
            self.store.update(keep)
        except Exception as exc:  # noqa: BLE001 - a config that will not save is an answer for the page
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
            jellyfin.update(token="", user="")
            if not (jellyfin.get("api_key") or "").strip():
                jellyfin["enabled"] = False   # nothing left to call Jellyfin with: a pause, files and libraries stay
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
    """The token coax calls Jellyfin with: the Quick Connect token, else the API key."""
    return (settings.get("token") or settings.get("api_key") or "").strip()


def _version():
    from app import VERSION
    return VERSION


def _iso(when):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(when)) if when else None


def _num(value):
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0
