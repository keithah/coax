"""Video on demand in Channels DVR: the provider's movies and series as library items, created through the DVR's API.

Channels DVR plays a ".strm" file (a text file holding one video address) as a regular library item: listed with the
user's movies and shows, searchable, with watch state and resume. Its folder scanner imports such files slowly: it
looks every title up (Channels' ContentDB and TMDB, one title after another) and reads through the whole folder for
each file, about two seconds a movie, days for a large provider. coax does not wait for it. It writes the files into
a hidden folder inside the DVR's Imports folder (mounted at /imports), which the scanner skips (it never enters a
folder whose name starts with a dot):

  Movies/.coax/<provider id>/<Title (Year)>/<Title (Year)>.strm
  TV/.coax/<provider id>/<Show (Year)>/Season 01/<Show (Year)> - S01E02.strm

(one folder per movie: on every item it adds, the DVR reads through the item's whole folder looking for extras, and a
folder of 100,000 movies would make each one take a second), and creates each item itself with the DVR's own restore call (POST /dvr/files, the one its backups use), carrying the
provider's title, year, artwork, plot and TMDB id. That takes milliseconds an item and needs no lookup, so a title is
in the library as soon as the provider lists it. A show is a DVR group (id coax-<provider>-<series id>) that its first
episode creates; coax names it and gives it its artwork. The files stay on disk because the DVR plays and keeps an item
only while its file exists.

Then, in the background, coax fills in what the provider did not have: each movie and show is matched on TMDB through
the DVR (PUT /dvr/files/<id>/matches/tmdb/movies/<tmdb id>, PUT /dvr/groups/<id>/matches/tmdb/<tmdb id>), by the
provider's TMDB id when it has one, else by a search for the title and year. The DVR then fetches the full metadata
(poster, plot, cast, runtime, rating; every episode's title, plot and runtime). Several run at once; the scanner could
only do one.

Each file holds coax's own address (<Base URL>/vod/<provider>/<m|e>/<id>.<ext>), never the provider's: the login
stays out of the DVR, and every play goes through coax, which holds a line slot for it (app/vodproxy.py).

Each title carries a Channels DVR label for every provider group it came from ("Provider · Group"), so the library
can be searched and filtered by group. Earlier versions kept a DVR collection per group and a Personal Section; a
collection of 20,000 titles opened slowly, so coax deletes the ones it made and labels the titles instead. The titles
are always listed in the main Movies and TV Shows too: Channels DVR's search only finds titles there, and a large
provider is unusable without search. Titles an earlier version set to Hidden are shown again on the next sync. Removed titles are deleted from the DVR one by one, never with
a DVR-wide prune. Nothing outside Movies/.coax and TV/.coax is written or removed, except the scanner-imported files
of the earlier layout (Movies/coax, TV/coax), which are taken out of the DVR once.
"""

import json
import logging
import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger("coax.vod")

IMPORTS_DIR = "/imports"
SUBDIR = ".coax"             # hidden: Channels DVR's scanner never enters a folder whose name starts with a dot
OLD_SUBDIR = "coax"          # the earlier, scanned layout
TICK_SECONDS = 60
EPISODE_BUDGET = 1800        # seconds of get_series_info calls per sync; the next sync carries on
BATCH_SERIES = 300           # episode lists read before the batch goes to Channels DVR...
BATCH_SECONDS = 600          # ...or after this long, whichever comes first
CONTINUE_AFTER = 900         # a sync that ran out of time carries on this soon, not at the next refresh
THROTTLE_WAIT = 3600         # after EPISODE_FAILURES failed calls in a row, the panel rests this long
CREATE_WORKERS = 6            # threads feeding Channels DVR; how many of their writes it gets at once is WriteGate's
CREATE_TIMEOUT = 900         # an add is never given up early: Channels DVR finishes it anyway (giving up made copies)
GATE_MAX = 4                 # writes (adds, labels, deletes, matches) in Channels DVR at once, at most...
GATE_START = 2               # ...starting here
GATE_SLOW = 12.0             # a write that took longer: halve the limit and rest
GATE_FAST = 8.0              # a run of 20 writes quicker than this: one more at once
GATE_REST = 15.0             # seconds without new writes after a slow or busy (503) answer
REMOVE_BATCH = 500         # titles removed from Channels DVR between checks for new hand-picks
DELETION_CHECKS = 300      # hand-picks checked for a deletion in Channels DVR per sync
MATCH_WORKERS = 4            # TMDB matches through the DVR at once (each is about a second of the DVR's lookups)
MATCH_RETRY = 600            # a match that failed on an error (not "no match") is tried again after this long
SAVE_EVERY = 30.0            # seconds between state saves during a long run
POSTER = "https://image.tmdb.org/t/p/w780%s"
FANART = "https://image.tmdb.org/t/p/original%s"
_BAD_CHARS = re.compile(r'[\\/*?"<>|\x00-\x1f]')
_GROUP_ID = re.compile(r"[^A-Za-z0-9_-]")
_EP_TAG = re.compile(r"^.*?\bS\d{1,3}\s*E\d{1,4}\b\s*[-–:.]*\s*", re.IGNORECASE)


def _dvr_on(cfg):
    from app import channels_dvr   # imported late like the rest of this module's Channels DVR calls
    return channels_dvr.is_on(cfg)


def imports_ready(path=None):
    """(True, "") when the Channels DVR Imports folder is mounted, else (False, why)."""
    path = path or IMPORTS_DIR
    if not os.path.isdir(path):
        return False, ("Channels DVR's Imports folder is not connected to coax. Mount it at /imports "
                       "(CHANNELS_DVR_IMPORTS in the compose .env), then recreate the container.")
    if not (os.path.isdir(os.path.join(path, "Movies")) or os.path.isdir(os.path.join(path, "TV"))):
        return False, ("The folder mounted at /imports is not Channels DVR's Imports folder (it has no Movies or TV "
                       "folder). Point CHANNELS_DVR_IMPORTS at the Imports folder inside the DVR's storage folder.")
    for kind in ("Movies", "TV"):
        mine = os.path.join(path, kind, SUBDIR)
        folder = mine if os.path.isdir(mine) else os.path.join(path, kind)
        if os.path.isdir(folder) and not os.access(folder, os.W_OK | os.X_OK):
            return False, ("coax cannot write to %s in the Channels DVR Imports folder (uid 1000 needs write access)."
                           % folder.replace(path, "Imports", 1))
    return True, ""


def _makedirs(path):
    """Create a folder and its missing parents open to everyone (777). coax never changes an owner: the folders and
    files it makes must stay usable by whatever user Channels DVR and the host's tools run as."""
    missing = []
    while path and not os.path.isdir(path):
        missing.append(path)
        path = os.path.dirname(path)
    for folder in reversed(missing):
        try:
            os.mkdir(folder)
        except FileExistsError:
            continue
        try:
            os.chmod(folder, 0o777)
        except OSError:
            pass


def safe_name(text, limit=150):
    """A file or folder name every file system takes: no path or reserved characters, ':' as ' -'."""
    text = _BAD_CHARS.sub("", (text or "").replace(":", " -"))
    text = re.sub("[\ud800-\udfff]", "", text)   # a surrogate title must not crash the length loop or the filesystem
    text = " ".join(text.split()).strip(" .")
    while len(text.encode("utf-8")) > limit:
        text = text[:-1]
    return text.strip(" .") or "Untitled"


def group_id(pid, series_id):
    """The DVR group id of one of coax's shows."""
    return _GROUP_ID.sub("_", "coax-%s-%s" % (pid, series_id))


def vod_hours(provider):
    """Hours between VOD syncs: the provider's refresh schedule, at least 12 (the movie and series lists are tens of
    megabytes), None for a provider refreshed by hand (refresh_hours 0)."""
    try:
        hours = float(provider.get("refresh_hours", 24))
    except (TypeError, ValueError):
        hours = 24.0
    if hours == 0:
        return None
    return max(hours, 12.0) if hours == hours and hours > 0 else 24.0


def _vod_of(provider):
    return provider.get("vod") if isinstance(provider.get("vod"), dict) else {}


def selected(provider):
    """The provider's AVAILABLE groups (the Providers page): (movie groups, series groups). Their titles show in the
    On demand catalog; only Add all groups and hand-picked titles go to Channels DVR."""
    vod = _vod_of(provider)
    return list(vod.get("movies") or []), list(vod.get("series") or [])


def add_all(provider):
    """Groups whose every title goes to Channels DVR, now and later: (movie groups, series groups), each a subset of
    the available groups. A config without `vod.all` (written before the catalog existed, when every picked group
    went to Channels DVR whole) counts every available group as Add all, so an upgrade changes nothing."""
    movies, series = selected(provider)
    chosen = _vod_of(provider).get("all")
    if not isinstance(chosen, dict):
        return movies, series
    return ([g for g in chosen.get("movies") or [] if g in movies],
            [g for g in chosen.get("series") or [] if g in series])


def picks(provider):
    """Hand-picked titles: (movie ids, series ids) as strings."""
    chosen = _vod_of(provider).get("picks")
    chosen = chosen if isinstance(chosen, dict) else {}
    return ({str(i) for i in chosen.get("movies") or []}, {str(i) for i in chosen.get("series") or []})


def plex_all(provider):
    """Groups whose every title is in coax's Plex server, now and later: (movie groups, series groups) as sets,
    each limited to the available groups. Unlike `add_all` there is no implied default: an older config sends
    nothing to Plex until the user turns a group on."""
    movies, series = selected(provider)
    chosen = _vod_of(provider).get("plex_all")
    chosen = chosen if isinstance(chosen, dict) else {}
    return ({g for g in chosen.get("movies") or [] if g in movies},
            {g for g in chosen.get("series") or [] if g in series})


def plex_picks(provider):
    """Titles hand-picked for Plex: (movie ids, series ids) as strings."""
    chosen = _vod_of(provider).get("plex_picks")
    chosen = chosen if isinstance(chosen, dict) else {}
    return ({str(i) for i in chosen.get("movies") or []}, {str(i) for i in chosen.get("series") or []})


def server_all(provider, dest):
    """Groups whose every title is in a media server destination ("jellyfin" or "emby"), now and later: (movie
    groups, series groups) as sets, each limited to the available groups. Like Plex, nothing is implied: an older
    config sends nothing there."""
    movies, series = selected(provider)
    chosen = _vod_of(provider).get(dest + "_all")
    chosen = chosen if isinstance(chosen, dict) else {}
    return ({g for g in chosen.get("movies") or [] if g in movies},
            {g for g in chosen.get("series") or [] if g in series})


def server_picks(provider, dest):
    """Titles hand-picked for a media server destination ("jellyfin" or "emby"): (movie ids, series ids) as
    strings."""
    chosen = _vod_of(provider).get(dest + "_picks")
    chosen = chosen if isinstance(chosen, dict) else {}
    return ({str(i) for i in chosen.get("movies") or []}, {str(i) for i in chosen.get("series") or []})


def jellyfin_all(provider):
    return server_all(provider, "jellyfin")


def jellyfin_picks(provider):
    return server_picks(provider, "jellyfin")


def emby_all(provider):
    return server_all(provider, "emby")


def emby_picks(provider):
    return server_picks(provider, "emby")


def materialize(vod):
    """The same choices with `all` and `picks` written out (an older config's implied Add all made explicit), so a
    change to one of them never changes what the others mean."""
    vod = dict(vod or {})
    if not isinstance(vod.get("all"), dict):
        vod["all"] = {"movies": list(vod.get("movies") or []), "series": list(vod.get("series") or [])}
    if not isinstance(vod.get("picks"), dict):
        vod["picks"] = {"movies": [], "series": []}
    for key in ("plex_all", "plex_picks", "jellyfin_all", "jellyfin_picks", "emby_all", "emby_picks"):
        if not isinstance(vod.get(key), dict):
            vod[key] = {"movies": [], "series": []}
    vod.pop("library", None)   # the old per-group "show in Movies" choice: every title is listed now
    return vod


_DV = re.compile(r"\b(dolby\s*vision|dovi|dv)\b", re.IGNORECASE)
_UHD = re.compile(r"\b(4k|uhd|2160p?)\b", re.IGNORECASE)


def quality(name, groups=()):
    """'DV', '4K' or 'HD' for one copy of a title, from the provider's own labels (its name and its groups). A copy
    with no label counts as HD: that is all a provider's list tells without opening the file."""
    text = " ".join([name or ""] + [g or "" for g in groups or ()])
    if _DV.search(text):
        return "DV"
    if _UHD.search(text):
        return "4K"
    return "HD"


def _source(content):
    """The provider title a Stream File plays: "m/123.mkv" from "<base>/vod/<pid>/m/123.mkv"."""
    return "/".join(content.strip().split("/")[-2:])


def _same_title(folder, name):
    """A kept folder still belongs to this title (the provider did not rename it): it is the name, or a copy of it."""
    short = safe_name(name, COPY_NAME_LIMIT).lower()
    folder = folder.lower()
    return folder == name.lower() or folder.startswith(short + " - ")


COPY_NAME_LIMIT = 120   # bytes of the title kept in a copy's name, leaving room for the group and a number


def _copy_names(name, groups):
    """Names for another copy of a title, in order of preference: the title with its group, then numbered. The
    title is trimmed first, so a long name still leaves room for the group and the number (the full name already
    belongs to the first copy)."""
    from app.names import clean_name
    tag = clean_name(groups[0]) if groups else "copy"
    short = safe_name(name, COPY_NAME_LIMIT)
    yield safe_name("%s - %s" % (short, safe_name(tag, 24)))
    for n in range(2, 10000):
        yield safe_name("%s - %s %d" % (short, safe_name(tag, 24), n))


TIER_LABELS = {"4k": "4K", "dv": "4K Dolby Vision"}
_TIER_WORDS = re.compile(r"(?<![a-z0-9])(?:4k[ ._-]?dv|dolby[ ._-]?vision|dovi|dv|4k|uhd|2160p?|hdr(?:10)?\+?)(?![a-z0-9])",
                         re.I)
_EMPTY_BRACKETS = re.compile(r"[(\[][\s/|+,&_.-]*[)\]]")
_LEFT_SEPARATORS = re.compile(r"([-–:|_])(?:\s+[-–:|_])+")


def tier_title(title, item):
    """A title as Channels DVR shows it: "Title (4K)" or "Title (4K Dolby Vision)" for those copies (the provider's
    "4K:" prefix is gone from the name), so the copies of one title do not carry one name. Only the shown title:
    the files and folders keep their names."""
    from app.providers import vod as vodcat
    label = TIER_LABELS.get(vodcat.copy_tier(item))
    if not label:
        return title
    bare = _EMPTY_BRACKETS.sub("", _TIER_WORDS.sub("", title))   # the name's own tier words go: the label says it
    return "%s (%s)" % (_LEFT_SEPARATORS.sub(r"\1", " ".join(bare.split())).strip(" -–:|_") or title, label)


def untier(title):
    """A shown title without the label tier_title gave it, for a TMDB search."""
    for label in TIER_LABELS.values():
        if title.endswith(" (%s)" % label):
            return title[:-len(" (%s)" % label)]
    return title


def group_label(provider, group):
    from app.names import clean_name
    return "%s · %s" % (provider.get("name") or provider.get("id"), clean_name(group))


def _genres(text):
    if not isinstance(text, str):
        return []
    out, seen = [], set()
    for g in re.split(r"[,/|]", text):
        g = g.strip()
        if g and g.lower() not in seen:
            seen.add(g.lower())
            out.append(g)
    return out[:5]


def _year(text):
    match = re.search(r"(?:19|20)\d\d", str(text or ""))
    return int(match.group(0)) if match else 0


def episode_title(title, season, number):
    """The episode's own name from a panel title like 'Show - S01E02 - Name' ('' when it is only the show)."""
    text = title.strip() if isinstance(title, str) else ""
    stripped = _EP_TAG.sub("", text, count=1).strip(" -–:.")
    if stripped != text:
        return stripped
    return "" if re.search(r"\bS\d{1,3}\s*E\d{1,4}\b", text, re.IGNORECASE) else text


class Plan:
    """What the provider's picks should look like in the DVR."""

    def __init__(self):
        self.files = {}      # relative path under /imports -> file content
        self.meta = {}       # relative path -> what the DVR item carries
        self.shows = {}      # group id -> the show's details
        self.members = {}    # (kind, group) -> movie paths, or show group ids
        self.titles = {}     # (kind, item id) -> name for the log and the Status page
        self.visible = set()         # paths shown in the main listings
        self.visible_shows = set()   # group ids shown in the main listings
        self.picked = set()          # paths and show group ids that are hand-picks (they go to Channels DVR first)
        self.present = {}            # "m:<movie id>" -> path, "s:<series id>" -> show group id
        self.picked_keys = set()     # "m:<id>" / "s:<id>" of the hand-picks the plan carries itself
        self.folders = {}            # show group id -> "TV/.coax/<pid>/<folder>/" (its episodes' path prefix)


def plan(provider, vod, episodes, base, keep=None):
    """Every file and item the provider's Add all groups and hand-picks should have in Channels DVR.

    Add all groups work as they always have: every title, one copy of a title that two of them list (labeled with
    both groups). A hand-pick is one exact copy (a movie or a series id) from an available group; a pick that an Add
    all group already carries is that group's. A pick of another copy of a title that is already there is a second
    copy beside the first (the user picked it on purpose), in a folder named with its group. A pick is labeled with
    each available group that lists it.

    `keep` ("m:<id>" -> path, "s:<id>" -> folder path, from the library state): a hand-pick that is already in
    Channels DVR keeps its place, so picking another copy later never moves (and replaces) the one that is there.
    Those are placed first, before Add all and before new picks."""
    from app.providers import vod as vodcat
    keep = keep or {}
    pid = provider["id"]
    out = Plan()
    avail_m, avail_s = (set(g) for g in selected(provider))
    all_m, all_s = add_all(provider)
    pick_m, pick_s = picks(provider)
    out.members = {("movies", g): [] for g in all_m}
    out.members.update({("series", g): [] for g in all_s})
    taken = {}   # lower-case path -> the path of the copy that stands for the title
    all_place = {}   # lower-case plain path -> the Add all copy of that title (beside a hand-pick, a copy name)

    def add_movie(movie, groups, picked, want=None):
        title, year = vodcat.title_year(movie.get("name"), movie.get("year"))
        name = safe_name("%s (%s)" % (title, year) if year else title)
        rel = "Movies/%s/%s/%s/%s.strm" % (SUBDIR, pid, name, name)   # a folder each: the DVR reads a file's folder
        if want and want.lower() not in taken and _same_title(want.split("/")[-2], name):
            rel = want   # a hand-pick already in Channels DVR stays where it is
        elif not picked and rel.lower() in all_place:
            rel = all_place[rel.lower()]   # Add all: the same title twice, the first copy stands for both
        elif rel.lower() in taken:
            if not picked and taken[rel.lower()] not in out.picked:
                rel = taken[rel.lower()]   # Add all: the same title twice, the first copy stands for both
            else:
                for copy in _copy_names(name, groups):
                    rel = "Movies/%s/%s/%s/%s.strm" % (SUBDIR, pid, copy, copy)
                    if rel.lower() not in taken:
                        break
        if not picked:
            plain = "Movies/%s/%s/%s/%s.strm" % (SUBDIR, pid, name, name)
            all_place.setdefault(plain.lower(), rel)   # where this title's Add all copy is
        if rel.lower() not in taken:
            taken[rel.lower()] = rel
            out.files[rel] = "%s/vod/%s/m/%s.%s\n" % (base, pid, movie["id"], movie.get("ext") or "mp4")
            out.meta[rel] = {"kind": "movie", "title": tier_title(title, movie), "year": year,
                             "tmdb": _canon_tmdb(movie.get("tmdb")), "image": movie.get("logo") or "", "plot": movie.get("plot") or "",
                             "genres": _genres(movie.get("genre")), "added": movie.get("added") or 0}
            out.titles[("movie", str(movie["id"]))] = "%s (%s)" % (title, year) if year else title
            out.visible.add(rel)
            if picked:
                out.picked.add(rel)
                out.picked_keys.add("m:%s" % movie["id"])
        out.present["m:%s" % movie["id"]] = rel
        for group in groups:
            members = out.members.setdefault(("movies", group), [])
            if rel not in members:
                members.append(rel)

    movies = vod.get("movies") or []

    def pick_groups(item, avail, everything):
        """The available groups of a hand-pick, or None when it is not a hand-pick of its own."""
        if everything.intersection(item.get("groups") or []):
            return None   # an Add all group carries it
        groups = [g for g in item.get("groups") or [] if g in avail]
        return groups or None

    for movie in movies:   # hand-picks already in Channels DVR first: they keep their place
        mid = str(movie.get("id"))
        if mid in pick_m and keep.get("m:" + mid):
            groups = pick_groups(movie, avail_m, set(all_m))
            if groups:
                add_movie(movie, groups, True, want=keep["m:" + mid])
    for movie in movies:
        groups = [g for g in movie.get("groups") or [] if g in all_m]
        if groups:
            add_movie(movie, groups, False)
    for movie in movies:
        mid = str(movie.get("id"))
        if mid in pick_m and "m:" + mid not in out.present:
            groups = pick_groups(movie, avail_m, set(all_m))
            if groups:
                add_movie(movie, groups, True)

    show_dirs = {}
    picked_dirs = set()   # folders of hand-picked shows: an Add all show of the same name gets its own
    all_dirs = {}         # plain folder -> (series id, folder) of the first Add all show with that name

    def add_show(show, groups, picked, want=None):
        title, year = vodcat.title_year(show.get("name"), show.get("year") or str(_year(show.get("release")) or ""))
        show_name = "%s (%s)" % (title, year) if year else title
        folder = safe_name(show_name)
        if want and want.lower() not in show_dirs and _same_title(want, folder):
            folder = want   # a hand-picked show already in Channels DVR stays where it is
        elif not picked and folder.lower() in all_dirs and all_dirs[folder.lower()][0] != show["id"]:
            # Add all: two series with one name, keep the first (the DVR would merge them anyway)
            out.present["s:%s" % show["id"]] = group_id(pid, all_dirs[folder.lower()][0])
            return
        elif folder.lower() in show_dirs and show_dirs[folder.lower()] != show["id"]:
            if not picked and folder.lower() not in picked_dirs:
                # Add all: two series with one name, keep the first (the DVR would merge them anyway)
                out.present["s:%s" % show["id"]] = group_id(pid, show_dirs[folder.lower()])
                return
            for folder in _copy_names(show_name, groups):
                if folder.lower() not in show_dirs:
                    break
        show_dirs[folder.lower()] = show["id"]
        if picked:
            picked_dirs.add(folder.lower())
        else:
            all_dirs.setdefault(safe_name(show_name).lower(), (show["id"], folder))
        gid = group_id(pid, show["id"])
        out.folders[gid] = "TV/%s/%s/%s/" % (SUBDIR, pid, folder)
        if picked:
            out.picked_keys.add("s:%s" % show["id"])
        seen = set()
        added = show.get("modified") or 0
        for ep in sorted((e for e in (episodes.get(show["id"]) or []) if isinstance(e, dict)),
                         key=lambda e: (_number(e.get("season")), _number(e.get("episode")))):
            season, number = _number(ep.get("season")), _number(ep.get("episode"))
            if number <= 0 or (season, number) in seen:
                continue
            seen.add((season, number))
            rel = "TV/%s/%s/%s/Season %02d/%s - S%02dE%02d.strm" % (SUBDIR, pid, folder, season, folder, season, number)
            out.files[rel] = "%s/vod/%s/e/%s.%s\n" % (base, pid, ep["id"], ep.get("ext") or "mp4")
            out.meta[rel] = {"kind": "episode", "gid": gid, "show": title, "season": season, "episode": number,
                             "title": episode_title(ep.get("title"), season, number), "plot": ep.get("plot") or "",
                             "image": ep.get("image") or "", "air": ep.get("air") or "",
                             "secs": ep.get("secs") or 0, "added": added}
            out.titles[("episode", str(ep["id"]))] = "%s S%02dE%02d" % (show_name, season, number)
            out.visible.add(rel)
            if picked:
                out.picked.add(rel)
        out.present["s:%s" % show["id"]] = gid
        if seen:
            out.shows[gid] = {"name": tier_title(title, show), "year": year, "tmdb": _canon_tmdb(show.get("tmdb")),
                              "image": show.get("logo") or "", "fanart": show.get("backdrop") or "",
                              "plot": show.get("plot") or "", "genres": _genres(show.get("genre")),
                              "release": show.get("release") or "", "added": added}
            for group in groups:
                out.members.setdefault(("series", group), []).append(gid)   # the show's episodes carry the label
            out.visible_shows.add(gid)
            if picked:
                out.picked.add(gid)

    series = vod.get("series") or []
    prefix = "TV/%s/%s/" % (SUBDIR, pid)
    for show in series:   # hand-picked shows already in Channels DVR first: they keep their folder
        sid = str(show.get("id"))
        spot = keep.get("s:" + sid) or ""
        if sid in pick_s and spot.startswith(prefix):
            groups = pick_groups(show, avail_s, set(all_s))
            if groups:
                add_show(show, groups, True, want=spot[len(prefix):].rstrip("/"))
    for show in series:
        groups = [g for g in show.get("groups") or [] if g in all_s]
        if groups:
            add_show(show, groups, False)
    for show in series:
        sid = str(show.get("id"))
        if sid in pick_s and "s:" + sid not in out.present:
            groups = pick_groups(show, avail_s, set(all_s))
            if groups:
                add_show(show, groups, True)
    # Labels: each title gets one for every group it is in ("Provider · Group"); an episode, its show's.
    labels = {}
    for (_kind, group), keys in out.members.items():
        name = group_label(provider, group)
        for key in keys:
            labels.setdefault(key, set()).add(name)
    for rel, meta in out.meta.items():
        meta["labels"] = sorted(labels.get(rel if meta["kind"] == "movie" else meta["gid"]) or ())
    return out


def file_body(rel, content, meta, hidden, now=None):
    """The DVR item for one file: the restore call's JSON."""
    kind, _sub, rest = rel.partition("/")            # "Movies" or "TV", then ".coax/<pid>/..."
    added = int(meta.get("added") or now or time.time())
    airing = {"Source": "coax", "Channel": "coax", "Time": added, "Tags": ["Stream"],
              "Duration": max(1, int(meta.get("secs") or 0))}   # the DVR requires these; a match sets the runtime
    if meta.get("plot"):
        airing["Summary"] = meta["plot"]
    if _clean_image(meta.get("image")):
        airing["Image"] = _clean_image(meta.get("image"))
    if meta["kind"] == "movie":
        group = "movies"
        airing.update(Title=meta["title"], Categories=["Movie"])
        if meta.get("year"):
            airing["ReleaseYear"] = int(meta["year"])
        if meta.get("genres"):
            airing["Genres"] = meta["genres"]
        if meta.get("tmdb"):
            airing.update(MovieID="tmdb/%s" % meta["tmdb"], ProgramID="tmdb/movie/%s" % meta["tmdb"])
    else:
        group = meta["gid"]
        airing.update(Title=meta["show"], Categories=["Episode", "Series"], SeriesID=group,
                      SeasonNumber=meta["season"], EpisodeNumber=meta["episode"])
        if meta.get("title"):
            airing["EpisodeTitle"] = meta["title"]
        if re.fullmatch(r"\d{4}-\d\d-\d\d", meta.get("air") or ""):
            airing["OriginalDate"] = meta["air"]
    body = {"GroupID": group, "ImportGroup": group, "ImportPath": "Imports/%s" % kind,
            "Path": rest, "VideoURL": content.strip(), "Completed": True, "CreatedAt": added, "Airing": airing}
    if meta.get("labels"):
        body["Labels"] = list(meta["labels"])
    if hidden:
        body["VisibilityMode"] = "hidden"
    return body


def show_body(show, tmdb=None):
    """The DVR group fields for a show: the provider's, with TMDB's where the provider has none."""
    tmdb = tmdb or {}

    def _s(v):
        return v if isinstance(v, str) else ""

    def _path(v):
        v = _s(v).strip()
        if len(v) <= 1 or not v.startswith("/"):
            return ""
        if any(c.isspace() or ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in v):
            return ""
        return v

    release = _s(show.get("release")) or _s(tmdb.get("first_air_date"))
    _genres = show.get("genres")
    _genres = _dedupe_ci([g.strip() for g in _genres if isinstance(g, str) and g.strip()])[:5] \
        if isinstance(_genres, list) else []
    if not _genres:
        _genres = list(dict.fromkeys(
            TMDB_GENRES[g] for g in (tmdb.get("genre_ids") if isinstance(tmdb.get("genre_ids"), list) else [])
            if isinstance(g, int) and not isinstance(g, bool) and g in TMDB_GENRES))[:5]
    body = {"Name": show["name"], "Categories": ["Show", "Series"],
            "Summary": _s(show.get("plot")) or _s(tmdb.get("overview")),
            "Image": _clean_image(show.get("image")) or ((POSTER % _path(tmdb.get("poster_path"))) if _path(tmdb.get("poster_path")) else ""),
            "FanArt": _clean_image(show.get("fanart")) or ((FANART % _path(tmdb.get("backdrop_path"))) if _path(tmdb.get("backdrop_path")) else ""),
            "Genres": _genres}
    year = _year(release) or _year(show.get("year"))
    if year:
        body["ReleaseYear"] = year
    if re.fullmatch(r"\d{4}-\d\d-\d\d", release):
        body["ReleaseDate"] = release
    return body


# TMDB's genre ids (movies and TV), for the genre names a search result leaves out.
TMDB_GENRES = {
    28: "Action", 12: "Adventure", 16: "Animation", 35: "Comedy", 80: "Crime", 99: "Documentary", 18: "Drama",
    10751: "Family", 14: "Fantasy", 36: "History", 27: "Horror", 10402: "Music", 9648: "Mystery", 10749: "Romance",
    878: "Science Fiction", 10770: "TV Movie", 53: "Thriller", 10752: "War", 37: "Western",
    10759: "Action & Adventure", 10762: "Kids", 10763: "News", 10764: "Reality", 10765: "Sci-Fi & Fantasy",
    10766: "Soap", 10767: "Talk", 10768: "War & Politics",
}


def needs_lookup(meta):
    """True when the provider left out something a library item should have: the TMDB id, the poster or the plot."""
    return not (meta.get("tmdb") and _clean_image(meta.get("image")) and meta.get("plot"))


def _canon_tmdb(value):
    """Canonical TMDB id (ASCII digits, leading zeros stripped, non-zero, bounded) or ""."""
    s = str(value or "").strip()
    if not re.fullmatch(r"[0-9]+", s):
        return ""
    s = s.lstrip("0")
    return s if 0 < len(s) <= 19 else ""


def with_tmdb(meta, found):
    """The provider's details, completed from a TMDB search result: what the provider has stays, what it lacks
    comes from TMDB. A result whose id is not the provider's own TMDB id is not used."""
    if not found or not _canon_tmdb(found.get("id")):
        return meta   # a result without a usable TMDB id enriches nothing
    if meta.get("tmdb") and _canon_tmdb(found.get("id")) != _canon_tmdb(meta.get("tmdb")):
        return meta
    out = dict(meta)
    out["tmdb"] = _canon_tmdb(found.get("id"))
    if not out.get("plot") and isinstance(found.get("overview"), str):
        out["plot"] = found["overview"]
    _poster = found.get("poster_path").strip() if isinstance(found.get("poster_path"), str) else ""
    if len(_poster) <= 1 or not _poster.startswith("/") or \
            any(c.isspace() or ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in _poster):
        _poster = ""
    if not _clean_image(out.get("image")) and _poster:
        out["image"] = POSTER % _poster
    if not out.get("year"):
        year = _year(found.get("release_date") or found.get("first_air_date"))
        out["year"] = str(year) if year else ""
    if not out.get("genres") and isinstance(found.get("genre_ids"), list):
        out["genres"] = list(dict.fromkeys(
            TMDB_GENRES[g] for g in found["genre_ids"]
            if isinstance(g, int) and not isinstance(g, bool) and g in TMDB_GENRES))[:5]
    return out


def _norm(text):
    if not isinstance(text, str):
        return ""
    text = text.lower().replace("&", " and ")
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text).split())


def best_match(results, title, year, name_keys=("title", "original_title"), date_key="release_date"):
    """The TMDB search result that is this title, or None: the same name (or one that holds the other, for
    subtitles), the same year give or take one when both are known; the most voted wins a tie."""
    want = _norm(title)
    if not want:
        return None
    year = _year(year)
    best, best_score = None, 0
    for item in results or []:
        if not isinstance(item, dict) or not _canon_tmdb(item.get("id")):
            continue
        names = [_norm(item.get(k)) for k in name_keys if item.get(k)]
        if want in names:
            score = 4
        elif any(n and (n.startswith(want) or want.startswith(n)) and min(len(n), len(want)) >= 4 for n in names):
            score = 2
        else:
            continue
        got = _year(item.get(date_key))
        if year and got:
            if abs(got - year) > 1:
                continue
            score += 2 if got == year else 1
        try:
            _votes = float(item.get("vote_count") or 0)
        except (TypeError, ValueError, OverflowError):
            _votes = 0.0
        score += min(_votes, 100000) / 1e6 if _votes == _votes else 0   # junk votes never crash the batch
        if score > best_score:
            best, best_score = item, score
    return best


class WriteGate:
    """How many writes coax lets into Channels DVR at once, set by how it answers. Channels DVR does its writes
    largely one after another, and each costs more on a big library: more at once only queue there, slow every app
    until it disconnects, and draw 503s (measured: 24 adds at once took 10 minutes each and pinned 12 cores). So
    every write waits here: a slow answer or a 503 halves the limit and rests; a run of quick ones adds one, never
    past GATE_MAX. Reads (GET) do not wait."""

    def __init__(self, maximum=GATE_MAX, start=GATE_START, clock=None):
        self.maximum, self.limit = maximum, min(start, maximum)
        self.busy, self.fast, self.rest_until = 0, 0, 0.0
        self.clock = clock or time.monotonic
        self.cond = threading.Condition()

    def enter(self):
        with self.cond:
            while self.busy >= self.limit or self.clock() < self.rest_until:
                left = self.rest_until - self.clock()
                self.cond.wait(timeout=min(1.0, left) if left > 0 else 1.0)
            self.busy += 1

    def leave(self, seconds, refused=False):
        with self.cond:
            self.busy -= 1
            if refused or seconds > GATE_SLOW:
                self.limit, self.fast = max(1, self.limit // 2), 0
                self.rest_until = self.clock() + GATE_REST
            elif seconds < GATE_FAST:
                self.fast += 1
                if self.fast >= 20 and self.limit < self.maximum:
                    self.limit, self.fast = self.limit + 1, 0
            self.cond.notify_all()


class _Preempted(Exception):
    """New hand-picks arrived while a long Add all import ran: the sync starts over with the picks first."""


CATALOG_NAMES_EVERY = 600.0   # seconds before a changed catalog's names are read again


def _dedupe_ci(values):
    """First spelling wins, duplicates by lower-case dropped (genre names)."""
    out, seen = [], set()
    for v in values:
        if v.lower() not in seen:
            seen.add(v.lower())
            out.append(v)
    return out


def _clean_image(value):
    """A provider image URL safe to hand the DVR: stripped str with no whitespace/control/
    surrogate characters ("" otherwise, so the TMDB poster path can still fill it)."""
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if any(c.isspace() or ord(c) < 32 or ord(c) == 127 or 0xD800 <= ord(c) <= 0xDFFF for c in value):
        return ""
    return value if value.lower().startswith(("http://", "https://")) else ""


def _number(value):
    """A season or episode number for a name, 0 when the provider's value is not a number."""
    if isinstance(value, bool):
        return 0
    try:
        got = int(value or 0)
    except (TypeError, ValueError, OverflowError):
        try:
            got = int(float(value))
        except (TypeError, ValueError, OverflowError):
            return 0
    return got if abs(got) <= 10 ** 6 else 0


class Library:
    """Creates the provider's items in the DVR, matches them on TMDB, keeps their labels."""

    def __init__(self, store, data_dir, imports_dir=None, dvr_call=None):
        self.store = store
        self.imports_dir = imports_dir or IMPORTS_DIR
        self.state_path = os.path.join(data_dir, "cache", "vod-state.json")
        self._dvr_call = dvr_call
        self._lock = threading.Lock()          # one sync at a time
        self._state_lock = threading.RLock()
        self._label_failed = {}   # provider id -> {file id: when labeling it last failed}
        self._gate = WriteGate()   # every write to Channels DVR waits its turn here
        self._wake = threading.Event()
        self._match_wake = threading.Event()
        self._wanted = set()
        self._urgent = set()                   # providers with new hand-picks: a running import yields to them
        self._preempted = False
        self._stop = threading.Event()
        self._thread = None
        self._matcher = None
        self._titles = {}
        self._titles_read = set()
        self._catalog_names = {}               # provider id -> (catalog stamp, {"m:id"/"e:id": name}, when read)
        self._names_reading = set()
        self._names_lock = threading.Lock()
        self._local = threading.local()
        self._saved_at = 0.0
        self.running = {}                      # provider id -> what the running sync is doing
        self.state = self._load_state()

    # -- state ------------------------------------------------------------------------------------------------------
    def _load_state(self):
        try:
            with open(self.state_path, encoding="utf-8") as handle:
                data = json.load(handle)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _save_state(self):
        from app.providers.catalog import atomic_write_json
        with self._state_lock:
            atomic_write_json(self.state_path, self.state)
            self._saved_at = time.monotonic()

    def _save_soon(self):
        if time.monotonic() - self._saved_at >= SAVE_EVERY:
            self._save_state()

    def _pstate(self, pid):
        st = self.state.setdefault(str(pid), {"collections": {}, "section": None})
        for key in ("files", "groups", "todo"):
            if not isinstance(st.get(key), dict):
                st[key] = {}
        return st

    def _titles_path(self, pid):
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", str(pid)) or "_"
        return os.path.join(os.path.dirname(self.state_path), "vod-%s-titles.json" % safe)

    def title(self, kind, item_id, provider_id=None):
        """A title's name for the log and the Status page; after a restart, read once from the last sync's list."""
        name = self._titles.get((kind, str(item_id)))
        if name is None and provider_id is not None and provider_id not in self._titles_read:
            self._titles_read.add(provider_id)
            from app.providers import vod as vodcat
            stored = vodcat._load_json(self._titles_path(provider_id)) or {}
            for key, value in stored.items():
                k, _sep, i = key.partition(":")
                self._titles.setdefault((k, i), value)
            name = self._titles.get((kind, str(item_id)))
        if name is None and provider_id is not None:
            name = self._catalog_title(kind, item_id, provider_id)
        return name

    def _catalog_title(self, kind, item_id, provider_id):
        """A title's name from the provider's catalog, for plays of titles that are not in Channels DVR (Plex,
        Jellyfin, Emby), or None while the names are not read yet. The names are read in the background (a catalog
        is tens of MB), never on a play's way to its first byte, and again at most every CATALOG_NAMES_EVERY seconds
        once the catalog or episode lists change."""
        from app.providers import vod as vodcat
        paths = (vodcat.cache_path(provider_id), vodcat.cache_path(provider_id, "-episodes"))
        stamp = tuple(os.path.getmtime(x) if os.path.exists(x) else 0 for x in paths)
        with self._names_lock:
            held = self._catalog_names.get(provider_id)
            stale = held is None or (held[0] != stamp and time.monotonic() - held[2] >= CATALOG_NAMES_EVERY)
            if stale and provider_id not in self._names_reading:
                self._names_reading.add(provider_id)
                threading.Thread(target=self._read_catalog_names, args=(provider_id, paths, stamp),
                                 name="vod-names", daemon=True).start()
        short = "m" if str(kind) in ("m", "movie") else "e"
        return held[1].get("%s:%s" % (short, item_id)) if held is not None else None

    def _read_catalog_names(self, provider_id, paths, stamp):
        from app.providers import vod as vodcat
        try:
            names = {}
            catalog = vodcat._load_json(paths[0]) or {}
            for m in catalog.get("movies") or []:
                names["m:%s" % m.get("id")] = vodcat.display_name(m.get("name") or "", m.get("year") or "")
            shows = {str(x.get("id")): vodcat.display_name(x.get("name") or "", x.get("year") or "")
                     for x in catalog.get("series") or []}
            for sid, held_eps in (vodcat._load_json(paths[1]) or {}).items():
                eps = held_eps.get("episodes") if isinstance(held_eps, dict) else held_eps
                for ep in eps or []:
                    show = shows.get(str(sid), "")
                    names["e:%s" % ep.get("id")] = ("%s S%02dE%02d" % (show, _number(ep.get("season")),
                                                                      _number(ep.get("episode")))
                                                    if show else (ep.get("title") or "episode %s" % ep.get("id")))
            for sid, eps in (catalog.get("episodes") or {}).items():   # M3U providers keep episodes in the catalog
                for ep in eps or []:
                    show = shows.get(str(sid), "")
                    names.setdefault("e:%s" % ep.get("id"), "%s S%02dE%02d" % (show, _number(ep.get("season")),
                                                                               _number(ep.get("episode")))
                                     if show else (ep.get("title") or "episode %s" % ep.get("id")))
            with self._names_lock:
                self._catalog_names[provider_id] = (stamp, names, time.monotonic())
        except Exception as exc:  # noqa: BLE001 - only names for the Status page and the log
            log.warning("VOD: titles of provider %s not read for names: %s", provider_id, exc)
        finally:
            with self._names_lock:
                self._names_reading.discard(provider_id)

    def status(self, provider_id):
        ok, why = imports_ready(self.imports_dir)
        st = dict(self.state.get(str(provider_id)) or {})
        for key in ("collections", "files", "groups", "todo", "hidden", "hidden_shows", "present", "where", "retry",
                    "check_from", "src", "labels", "uncertain", "max_id"):
            st.pop(key, None)
        todo = (self.state.get(str(provider_id)) or {}).get("todo") or {}
        st.update(imports_ok=ok, imports_message=why, running=self.running.get(str(provider_id)),
                  matching=len(todo))
        return st

    # -- the DVR ----------------------------------------------------------------------------------------------------
    def _call(self, cfg, method, path, body=None, timeout=30):
        if self._dvr_call is not None:
            return self._dvr_call(cfg, method, path, body)
        import requests
        from app import channels_dvr
        session = getattr(self._local, "session", None)
        if session is None:   # one kept-alive connection per worker thread: tens of thousands of calls
            session = self._local.session = requests.Session()
        url = channels_dvr.dvr_url(cfg) + path
        gated = method != "GET"
        if gated:
            self._gate.enter()
        started, refused = time.monotonic(), False
        try:
            resp = session.request(method, url, json=body, timeout=timeout,
                                   headers={"User-Agent": channels_dvr.USER_AGENT})
            refused = resp.status_code == 503
        except requests.RequestException as exc:
            refused = True
            raise channels_dvr.DvrError("could not reach Channels DVR at %s: %s" % (channels_dvr.dvr_url(cfg), exc))
        finally:
            if gated:
                self._gate.leave(time.monotonic() - started, refused)
        if not 200 <= resp.status_code < 300:
            detail = (resp.text or "").strip()[:300] or resp.reason
            raise channels_dvr.DvrError("Channels DVR answered %s for %s %s: %s"
                                        % (resp.status_code, method, path, detail))
        try:
            return resp.json()
        except ValueError:
            return resp.text

    def _delete_file(self, cfg, fid):
        """Delete one DVR item for good (trash, then permanently). Also removes its file, if still there."""
        try:
            self._call(cfg, "DELETE", "/dvr/files/%s" % fid)
            self._call(cfg, "PUT", "/dvr/files/%s/permanently_delete" % fid)
            return True
        except Exception as exc:  # noqa: BLE001 - one item that will not go never stops the rest
            if "answered 404 " in str(exc):
                return True   # already gone (deleted in Channels DVR): nothing left to delete
            log.warning("VOD: could not delete DVR item %s: %s", fid, exc)
            return False

    def _pool(self, workers, func, items):
        """Run func over items on a few threads; stops early when coax is stopping. Returns the results in order."""
        items = list(items)
        if not items:
            return []
        if self._dvr_call is not None or workers <= 1 or len(items) == 1:
            return [None if self._stop.is_set() else func(item) for item in items]
        with ThreadPoolExecutor(max_workers=workers) as pool:
            return list(pool.map(lambda item: None if self._stop.is_set() else func(item), items))

    # -- items ------------------------------------------------------------------------------------------------------
    def _create(self, cfg, pid, pl, rels, preemptible=False):
        """Create these files' items in the DVR, each with its labels. A new show's first episode goes alone (it
        creates the group), then coax names the group; the rest go in parallel.

        `preemptible`: new hand-picks (request(pid, urgent=True)) stop this run between items with _Preempted, so a
        pick never waits behind a long Add all import; the sync then starts over with the picks first."""
        st = self._pstate(pid)
        total, done = len(rels), [0]
        stopped = [False]
        failed = []

        def make(rel):
            if preemptible and (stopped[0] or self._urgent):   # any provider's new picks
                stopped[0] = True
                return
            meta = pl.meta[rel]
            if meta["kind"] == "movie" and needs_lookup(meta):
                meta = with_tmdb(meta, self._search_movie(cfg, pid, meta))
            body = file_body(rel, pl.files[rel], meta, hidden=rel not in pl.visible)
            floor = self._max_id(st)   # an item this add makes gets a higher id
            try:
                made = self._call(cfg, "POST", "/dvr/files", body, timeout=CREATE_TIMEOUT) or {}
            except Exception as exc:  # noqa: BLE001
                failed.append(str(exc))
                text = str(exc)
                if "could not reach" in text or any("answered %d " % c in text for c in (502, 503, 504)):
                    with self._state_lock:   # no clear answer: Channels DVR may still have made it
                        st.setdefault("uncertain", {})[rel] = floor
                return
            fid = str(made.get("ID") or "") if isinstance(made, dict) else ""
            if not fid:
                failed.append("no id in the answer")
                return
            with self._state_lock:
                st["files"][rel] = fid
                if fid.isascii() and fid.isdecimal() and len(fid) <= 18:
                    st["max_id"] = max(int(fid), st.get("max_id") or 0)
                st.setdefault("labels", {})[fid] = list(body.get("Labels") or [])
                if body.get("VisibilityMode") == "hidden":
                    st.setdefault("hidden", []).append(fid)
                if meta["kind"] == "movie":
                    st["todo"]["f:" + fid] = [meta.get("tmdb") or "", meta["title"], meta.get("year") or ""]
                done[0] += 1
                if done[0] % 200 == 0 or done[0] == total:
                    self.running[pid] = "%s to Channels DVR (%d of %d)" % (
                        "adding" if preemptible else "adding hand-picked titles", done[0], total)
                self._save_soon()

        new_groups, first, rest = set(), [], []
        for rel in rels:
            gid = pl.meta[rel].get("gid")
            if gid and gid not in st["groups"] and gid not in new_groups:
                new_groups.add(gid)
                first.append(rel)
            else:
                rest.append(rel)
        if not self._search_handle(pid):
            lead = next((r for r in rest if pl.meta[r]["kind"] == "movie"), None)
            if lead:   # one movie first: TMDB searches go through a DVR item, and this becomes it
                rest.remove(lead)
                make(lead)
        # Movies first (most of a library, and every one is a title of its own), then the shows, then their episodes.
        self._pool(CREATE_WORKERS, make, [r for r in rest if pl.meta[r]["kind"] == "movie"])
        self._pool(CREATE_WORKERS, make, first)
        made_groups = [g for g in sorted(new_groups) if any(st["files"].get(r) for r in first
                                                            if pl.meta[r].get("gid") == g)]
        self._pool(CREATE_WORKERS, lambda g: self._new_show(cfg, pid, pl, g), made_groups)
        self._pool(CREATE_WORKERS, make, [r for r in rest if pl.meta[r]["kind"] != "movie"])
        if failed:
            log.warning("VOD provider %s: %d of %d items not added to Channels DVR (first error: %s); the next sync "
                        "tries again", pid, len(failed), total, failed[0])
        self._save_state()
        if stopped[0]:
            raise _Preempted()

    def _adopt(self, cfg, pid, pl):
        """Titles whose add got no answer (timed out): Channels DVR may have made them anyway, and adding them again
        would make a second copy. Its item ids only grow, so the ids it handed out since are read one by one (from
        the highest id coax knew when the add failed, until 200 in a row do not exist) and an item with such a
        title's path is taken in as that title's. The rest are added as usual."""
        st = self._pstate(pid)
        unsure = st.get("uncertain") or {}
        if not unsure:
            return
        from app import channels_dvr
        want = {rel.split("/", 1)[1]: rel for rel in unsure if rel not in st["files"]}
        known = set(str(v) for v in st["files"].values())
        nid, misses, found, complete = max(0, min(int(v or 0) for v in unsure.values())) + 1, 0, [], True
        while want and misses < 200:
            if self._stop.is_set():
                complete = False
                break
            if str(nid) in known:   # one of coax's own: nothing to read
                nid, misses = nid + 1, 0
                continue
            try:
                item = self._call(cfg, "GET", "/dvr/files/%d" % nid)
            except channels_dvr.DvrError as exc:
                if "answered 404 " in str(exc):
                    nid, misses = nid + 1, misses + 1
                    continue
                complete = False   # busy or unreachable: try again next sync, keep the list
                break
            nid += 1
            if not (isinstance(item, dict) and item.get("ID")):
                misses += 1
                continue
            misses = 0
            rel = want.pop(item.get("Path"), None) if not item.get("Deleted") else None
            if rel:
                fid = str(item["ID"])
                meta = pl.meta.get(rel) or {}
                with self._state_lock:
                    st["files"][rel] = fid
                    if fid.isascii() and fid.isdecimal() and len(fid) <= 18:
                        st["max_id"] = max(int(fid), st.get("max_id") or 0)
                    st.setdefault("labels", {})[fid] = [x for x in item.get("Labels") or []
                                                        if x in (meta.get("labels") or [])]
                    if meta.get("kind") == "movie":
                        st["todo"]["f:" + fid] = [meta.get("tmdb") or "", meta.get("title") or "",
                                                  meta.get("year") or ""]
                found.append(rel)
        with self._state_lock:
            if complete:
                st["uncertain"] = {}
            else:
                for rel in found:
                    st["uncertain"].pop(rel, None)
        # A show whose first episode was taken in still needs its name, artwork and TMDB match.
        for gid in sorted({(pl.meta.get(rel) or {}).get("gid") for rel in found} - {None}):
            if gid not in st["groups"] and gid in pl.shows:
                self._new_show(cfg, pid, pl, gid)
        if found:
            log.info("VOD provider %s: %d titles whose add timed out were made after all; taken in, not added again",
                     pid, len(found))
        self._save_state()

    def _max_id(self, st):
        """The highest item id coax holds for this provider (kept as it grows; worked out once)."""
        with self._state_lock:
            if "max_id" not in st:
                st["max_id"] = max([int(v) for v in st["files"].values()
                                    if str(v).isascii() and str(v).isdecimal() and len(str(v)) <= 18] or [0])
            return st["max_id"]

    def _search_handle(self, pid):
        """A movie item of coax's to run TMDB searches through: the DVR's search takes any item's id with ?q=."""
        files = self._pstate(pid)["files"]
        return next((fid for rel, fid in files.items() if rel.startswith("Movies/")), None)

    def _search_movie(self, cfg, pid, meta):
        """coax's own TMDB lookup for a movie the provider left thin: the DVR's TMDB search (Channels DVR's own
        access, no API key), the result picked by coax (same name, year within one; the provider's TMDB id wins)."""
        handle = self._search_handle(pid)
        if not handle:
            return None
        from urllib.parse import quote
        title = untier(meta["title"])
        try:
            results = self._call(cfg, "GET", "/dvr/files/%s/matches/tmdb/movies?q=%s" % (handle, quote(title, errors="replace")))
        except Exception as exc:  # noqa: BLE001
            log.debug("VOD: TMDB search for %s failed: %s", title, exc)
            return None
        if meta.get("tmdb"):
            return next((r for r in results or [] if isinstance(r, dict)
                         and _canon_tmdb(r.get("id")) == _canon_tmdb(meta.get("tmdb"))), None)
        return best_match(results, title, meta.get("year"))

    def _search_show(self, cfg, gid, show):
        from urllib.parse import quote
        name = untier(show["name"])
        try:
            results = self._call(cfg, "GET", "/dvr/groups/%s/matches/tmdb?q=%s" % (gid, quote(name, errors="replace")))
        except Exception as exc:  # noqa: BLE001
            log.debug("VOD: TMDB search for %s failed: %s", name, exc)
            return None
        if show.get("tmdb"):
            return next((r for r in results or [] if isinstance(r, dict)
                         and _canon_tmdb(r.get("id")) == _canon_tmdb(show.get("tmdb"))), None)
        return best_match(results, name, show.get("year"), ("name", "original_name"), "first_air_date")

    def _new_show(self, cfg, pid, pl, gid):
        st = self._pstate(pid)
        show = dict(pl.shows[gid])
        found = self._search_show(cfg, gid, show) if needs_lookup(show) else None
        if found:
            show["tmdb"] = _canon_tmdb(found.get("id"))
            if not show.get("genres") and isinstance(found.get("genre_ids"), list):
                show["genres"] = list(dict.fromkeys(
                    TMDB_GENRES[g] for g in found["genre_ids"]
                    if isinstance(g, int) and not isinstance(g, bool) and g in TMDB_GENRES))[:5]
        hidden_ok = True
        named_ok = False
        try:
            self._call(cfg, "PUT", "/dvr/groups/%s" % gid, show_body(show, found), timeout=CREATE_TIMEOUT)
            named_ok = True
            if gid not in pl.visible_shows:
                hidden_ok = False
                self._call(cfg, "PUT", "/dvr/groups/%s/visibility/hidden" % gid, timeout=CREATE_TIMEOUT)
                hidden_ok = True
        except Exception as exc:  # noqa: BLE001 - its TMDB match below still names it
            log.warning("VOD: could not name show %s in Channels DVR: %s", show["name"], exc)
        with self._state_lock:
            st["groups"][gid] = 1   # it exists, named or not: a show deleted in Channels DVR is found by this
            if named_ok:
                unnamed = st.get("unnamed_groups") or []
                if gid in unnamed:
                    unnamed.remove(gid)
            else:
                # Not named: remembered and retried from _visibility (only first-episode creation
                # calls this otherwise, so a failed naming would never be tried again).
                unnamed = st.setdefault("unnamed_groups", [])
                if gid not in unnamed:
                    unnamed.append(gid)
            if named_ok and gid not in pl.visible_shows and hidden_ok:   # else _visibility hides it on the next sync
                hidden = st.setdefault("hidden_shows", [])
                if gid not in hidden:
                    hidden.append(gid)
            st["todo"]["g:" + gid] = [show.get("tmdb") or "", show["name"], show.get("year") or ""]

    def _visibility(self, cfg, pid, pl):
        """Show or hide existing items when a group's choice changed. Only changes are sent."""
        st = self._pstate(pid)
        for gid in list(st.get("unnamed_groups") or []):   # naming a show failed earlier: try again now
            if gid in pl.shows:
                self._new_show(cfg, pid, pl, gid)
            st = self._pstate(pid)
        files = {fid: rel for rel, fid in st["files"].items() if rel in pl.files}
        want = {fid for fid, rel in files.items() if rel not in pl.visible}
        done = set(st.get("hidden") or []) & set(files)

        def put(path):
            """True when it took (or the item is gone); a failure is tried again next sync."""
            try:
                self._call(cfg, "PUT", path)
                return True
            except Exception as exc:  # noqa: BLE001
                return "answered 404 " in str(exc)
        hide = sorted(want - done)
        show = sorted(done - want)
        hid = [f for f, ok in zip(hide, self._pool(CREATE_WORKERS, lambda f: put("/dvr/files/%s/visibility/hidden" % f),
                                                   hide)) if ok]
        shown = [f for f, ok in zip(show, self._pool(CREATE_WORKERS, lambda f: put("/dvr/files/%s/visibility/main" % f),
                                                     show)) if ok]
        st["hidden"] = sorted((done - set(shown)) | set(hid))
        groups = set(st["groups"]) & set(pl.shows)
        want_g = groups - pl.visible_shows
        done_g = set(st.get("hidden_shows") or []) & groups
        hid_g = [g for g in sorted(want_g - done_g) if put("/dvr/groups/%s/visibility/hidden" % g)]
        shown_g = [g for g in sorted(done_g - want_g) if put("/dvr/groups/%s/visibility/main" % g)]
        st["hidden_shows"] = sorted((done_g - set(shown_g)) | set(hid_g))

    def _drop_missing(self, cfg, pid, pl):
        """Delete from the DVR the items and shows the picks no longer have."""
        st = self._pstate(pid)
        src = st.setdefault("src", {})   # path -> the provider title it plays ("m/123.mkv")
        # A path that now plays another title (a copy moved in) is a new item: the old one, with the old title's
        # match and group, goes.
        changed = {rel for rel in pl.files if rel in st["files"] and src.get(rel) not in (None, _source(pl.files[rel]))}
        gone = [(rel, fid) for rel, fid in st["files"].items() if rel not in pl.files or rel in changed]
        stopped = False
        for start in range(0, len(gone), REMOVE_BATCH):
            if start and self._urgent:   # new hand-picks: they go first, the removal carries on after them
                stopped = True
                changed.intersection_update(rel for rel, _fid in gone[:start])
                break
            self.running[pid] = "removing titles from Channels DVR (%d of %d)" % (start, len(gone))
            chunk = gone[start:start + REMOVE_BATCH]
            done = self._pool(CREATE_WORKERS, lambda item: self._delete_file(cfg, item[1]), chunk)
            with self._state_lock:
                for (rel, fid), ok in zip(chunk, done):
                    if ok is not True:   # the old item is still there: try again next sync (never two items, no orphan)
                        changed.discard(rel)
                        continue
                    st["files"].pop(rel, None)
                    st["todo"].pop("f:" + fid, None)
                    src.pop(rel, None)
        with self._state_lock:
            for rel in changed:
                gid = (pl.meta.get(rel) or {}).get("gid")
                if gid:   # Channels DVR may drop a show with its last episode: create and name it again
                    st["groups"].pop(gid, None)
        for rel in changed:   # deleting the item took its file too; the new one needs it
            self._write_one(rel, pl.files[rel])
        if stopped:
            self._note_present(pid, pl)   # what was removed is no longer shown as in Channels DVR
            self._save_state()
            raise _Preempted()
        for gid in [g for g in st["groups"] if g not in pl.shows]:
            try:
                self._call(cfg, "DELETE", "/dvr/groups/%s" % gid)
            except Exception as exc:  # noqa: BLE001
                if "answered 404 " not in str(exc):
                    # Still in Channels DVR: keep it in state so the next sync retries the delete
                    # (popping here orphaned the show permanently).
                    log.warning("VOD: could not delete show %s from Channels DVR: %s", gid, exc)
                    continue
            with self._state_lock:
                st["groups"].pop(gid, None)
                st["todo"].pop("g:" + gid, None)
        return len(gone)

    def _drop_collections(self, cfg, st):
        """Delete the collections and Personal Section an earlier version of coax made (only those: by the ids it kept),
        once. Titles are labeled instead: a collection of 20,000 titles opened slowly and each add rewrote it."""
        cols, sid = st.get("collections") or {}, st.get("section")
        if not cols and not sid:
            return
        existing = {str(c.get("ID")) for c in self._call(cfg, "GET", "/dvr/collections/content") or []}
        for cid in cols.values():
            if str(cid) in existing:
                self._call(cfg, "DELETE", "/dvr/collections/content/%s" % cid)
        if sid and sid in {str(s.get("ID")) for s in self._call(cfg, "GET", "/dvr/custom_sections") or []}:
            self._call(cfg, "DELETE", "/dvr/custom_sections/%s" % sid)
        st["collections"], st["section"] = {}, None
        self._save_state()

    def _labels(self, cfg, provider, pl):
        """Each title's labels in Channels DVR: one for every group it is in. New titles get them when they are added;
        this brings the rest up to date (a title already there from an earlier version, or one whose groups changed).
        coax only adds and takes away its own labels (what it set is kept in the state), so the user's own stay. One
        label at a time through Channels DVR's label calls (PUT/DELETE /dvr/files/<id>/labels/<label>), never the
        whole item: a whole-item PUT could write back an item the TMDB matcher had just matched. A title that fails
        rests an hour. In batches, yielding to new hand-picks like an import."""
        pid = provider["id"]
        st = self._pstate(pid)
        try:
            self._drop_collections(cfg, st)
        except Exception as exc:  # noqa: BLE001 - tried again next sync
            log.warning("VOD provider %s: earlier collections not removed yet: %s", pid, exc)
        mine = st.setdefault("labels", {})
        with self._state_lock:   # titles no longer there
            for fid in set(mine) - set(st["files"].values()):
                mine.pop(fid, None)
        resting = self._label_failed.setdefault(pid, {})
        now = time.time()
        todo = [(fid, pl.meta[rel].get("labels") or []) for rel, fid in list(st["files"].items())
                if rel in pl.meta and mine.get(fid) != (pl.meta[rel].get("labels") or [])
                and now - resting.get(fid, 0) >= 3600]
        failed = []
        from urllib.parse import quote
        from app import channels_dvr

        def relabel(item):
            fid, want = item
            try:
                try:
                    cur = self._call(cfg, "GET", "/dvr/files/%s" % fid)
                except channels_dvr.DvrError as exc:
                    if "answered 404 " not in str(exc):
                        raise
                    cur = None   # gone from Channels DVR: nothing to label
                if isinstance(cur, dict) and cur.get("ID") and not cur.get("Deleted"):
                    have = set(cur.get("Labels") or ())
                    for label in want:
                        if label not in have:
                            self._call(cfg, "PUT", "/dvr/files/%s/labels/%s" % (fid, quote(label, safe="", errors="replace")))
                    for label in set(mine.get(fid) or ()) - set(want):
                        if label in have:
                            self._call(cfg, "DELETE", "/dvr/files/%s/labels/%s" % (fid, quote(label, safe="", errors="replace")))
            except Exception as exc:  # noqa: BLE001 - tried again in an hour (a 404 here: no label calls)
                failed.append(str(exc))
                resting[fid] = time.time()
                return
            with self._state_lock:
                mine[fid] = list(want)
                resting.pop(fid, None)

        for start in range(0, len(todo), REMOVE_BATCH):
            if start and self._urgent:
                self._save_state()
                raise _Preempted()
            self.running[pid] = "labeling titles in Channels DVR (%d of %d)" % (start, len(todo))
            self._pool(CREATE_WORKERS, relabel, todo[start:start + REMOVE_BATCH])
            self._save_soon()
        if failed:
            log.warning("VOD provider %s: %d titles not labeled yet (first error: %s); tried again in an hour", pid,
                        len(failed), failed[0])

    # -- TMDB matching ----------------------------------------------------------------------------------------------
    def _match_one(self, cfg, pid, key, hint):
        """Match one movie or show on TMDB through the DVR. Returns True (matched), False (no match: not tried
        again) or None (an error: tried again later)."""
        hint = hint if isinstance(hint, (list, tuple)) else []
        tmdb, title, year = (list(hint) + ["", "", ""])[:3]
        tmdb = _canon_tmdb(tmdb)   # a corrupt persisted hint must not crash or misfire the match
        title = untier(title if isinstance(title, str) else "")
        year = year if isinstance(year, str) else (str(year) if isinstance(year, int) and not isinstance(year, bool) else "")
        kind, _sep, ident = key.partition(":")
        try:
            if kind == "f":
                if not tmdb:
                    found = best_match(self._call(cfg, "GET", "/dvr/files/%s/matches/tmdb/movies" % ident), title, year)
                    if found is None:
                        from urllib.parse import quote
                        found = best_match(self._call(cfg, "GET", "/dvr/files/%s/matches/tmdb/movies?q=%s"
                                                      % (ident, quote(title, errors="replace"))), title, year)
                    if found is None:
                        return False
                    tmdb = _canon_tmdb(found.get("id"))
                    if not tmdb:
                        return False
                self._call(cfg, "PUT", "/dvr/files/%s/matches/tmdb/movies/%s" % (ident, tmdb), timeout=120)
                return True
            from urllib.parse import quote
            results = self._call(cfg, "GET", "/dvr/groups/%s/matches/tmdb?q=%s" % (ident, quote(title, errors="replace"))) or []
            if tmdb:
                found = next((r for r in results if isinstance(r, dict) and _canon_tmdb(r.get("id")) == tmdb), None) \
                    or {"id": int(tmdb)}
            else:
                found = best_match(results, title, year, ("name", "original_name"), "first_air_date")
                if found is None:
                    return False
            _fid = _canon_tmdb(found.get("id") if isinstance(found, dict) else None)
            if not _fid:
                return False
            found = dict(found, id=int(_fid))
            self._call(cfg, "PUT", "/dvr/groups/%s/matches/tmdb/%s" % (ident, found["id"]), found, timeout=300)
            if found.get("overview") or found.get("poster_path"):
                group = self._call(cfg, "GET", "/dvr/groups/%s" % ident) or {}
                show = {"name": group.get("Name") or title, "year": year, "plot": group.get("Summary") or "",
                        "image": group.get("Image") or "", "fanart": group.get("FanArt") or "",
                        "genres": group.get("Genres") or [], "release": group.get("ReleaseDate") or ""}
                self._call(cfg, "PUT", "/dvr/groups/%s" % ident, show_body(show, found))
            return True
        except Exception as exc:  # noqa: BLE001
            log.debug("VOD: TMDB match of %s %s failed: %s", key, title, exc)
            return None

    def match_pending(self, limit=None):
        """Work through every provider's unmatched movies and shows, a few at a time. Returns how many were done."""
        cfg = self.store.get()
        if not _dvr_on(cfg):
            return 0
        handled = 0
        for pid in list(self.state):
            provider = next((p for p in cfg.get("providers") or [] if p.get("id") == pid), None)
            if provider is None or provider.get("enabled", True) is False:
                continue
            if self.running.get(pid):
                continue   # titles are being added: the DVR writes one thing at a time, adding comes first
            st = self._pstate(pid)
            now = time.time()
            retry = st.setdefault("retry", {})
            with self._state_lock:   # snapshot under the lock the sync thread mutates todo under (Dec 2026 review)
                todo = [(k, v) for k, v in list(st["todo"].items()) if retry.get(k, 0) <= now]
            todo.sort(key=lambda kv: kv[0][0] != "g")   # shows first: one match fills every episode
            if limit is not None:
                todo = todo[:limit]
            if not todo:
                continue
            stats = {"matched": 0, "none": 0, "error": 0}

            def one(item):
                key, hint = item
                result = self._match_one(cfg, pid, key, hint)
                with self._state_lock:
                    if result is None:
                        retry[key] = time.time() + MATCH_RETRY
                        stats["error"] += 1
                    else:
                        st["todo"].pop(key, None)
                        retry.pop(key, None)
                        stats["matched" if result else "none"] += 1
                    self._save_soon()
            self._pool(MATCH_WORKERS, one, todo)
            handled += len(todo)
            self._save_state()
            log.info("VOD provider %s: %d matched on TMDB, %d with no match, %d to try again; %d left", pid,
                     stats["matched"], stats["none"], stats["error"], len(st["todo"]))
        return handled

    # -- files ------------------------------------------------------------------------------------------------------
    def _roots(self, pid, sub=SUBDIR):
        return [os.path.join(self.imports_dir, "Movies", sub, str(pid)),
                os.path.join(self.imports_dir, "TV", sub, str(pid))]

    def _existing(self, pid):
        out = {}
        for root in self._roots(pid):
            for folder, _dirs, names in os.walk(root):
                for name in names:
                    if name.endswith(".strm"):
                        full = os.path.join(folder, name)
                        out[os.path.relpath(full, self.imports_dir).replace(os.sep, "/")] = full
        return out

    def _write_one(self, rel, content):
        # A surrogate in a title/id/base must not abort the whole publish: strip it from
        # both the path and the .strm content (the URL then simply 404s at play time).
        rel = re.sub("[\ud800-\udfff]", "", rel)
        content = re.sub("[\ud800-\udfff]", "", content)
        full = os.path.join(self.imports_dir, *rel.split("/"))
        _makedirs(os.path.dirname(full))
        tmp = full + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            handle.write(content)
        try:
            os.chmod(tmp, 0o666)
        except OSError:
            pass
        os.replace(tmp, full)

    def _write(self, pid, files):
        """Make the provider's folders hold exactly these files. Returns (count written, paths deleted)."""
        existing = self._existing(pid)
        written, deleted = 0, []
        for rel, content in files.items():
            full = os.path.join(self.imports_dir, *rel.split("/"))
            if rel in existing:
                try:
                    with open(full, encoding="utf-8") as handle:
                        if handle.read() == content:
                            continue
                except OSError:
                    pass
            self._write_one(rel, content)
            written += 1
        for rel, full in existing.items():
            if rel not in files:
                try:
                    os.unlink(full)
                    deleted.append(rel)
                except OSError as exc:
                    log.warning("VOD: could not remove %s: %s", rel, exc)
        for root in self._roots(pid):
            folders = [w[0] for w in os.walk(root)] + [os.path.dirname(root)]   # down to Movies/.coax, TV/.coax
            for folder in sorted(folders, key=len, reverse=True):
                try:
                    if not os.listdir(folder):
                        os.rmdir(folder)
                except OSError:
                    pass
        return written, deleted

    def _migrate(self, cfg, pid):
        """Take the earlier, scanner-imported layout (Movies/coax/<pid>, TV/coax/<pid>) out of the DVR and the disk
        once: its items would stand beside the new ones."""
        old = [r for r in self._roots(pid, OLD_SUBDIR) if os.path.isdir(r)]
        if not old:
            return
        self.running[pid] = "removing the earlier scanned titles"
        marks = ("/Imports/Movies/%s/%s/" % (OLD_SUBDIR, pid), "/Imports/TV/%s/%s/" % (OLD_SUBDIR, pid))
        ids = []
        if ((cfg.get("channels_dvr") or {}).get("url") or "").strip():
            for kind in ("movies", "episodes"):
                for item in self._call(cfg, "GET", "/api/v1/%s?source=stream-files" % kind, timeout=600) or []:
                    if any(m in str(item.get("path") or "") for m in marks) and item.get("id"):
                        ids.append(str(item["id"]))
            ids = list(dict.fromkeys(ids))
            done = self._pool(CREATE_WORKERS, lambda fid: self._delete_file(cfg, fid), ids)
            if not all(ok is True for ok in done):
                # Some old-layout items survive in Channels DVR: keep the folders (and the hidden
                # state) so the next sync retries instead of orphaning the items permanently.
                log.warning("VOD provider %s: earlier scanned layout not fully removed; keeping it for the next sync", pid)
                return
        for root in old:
            shutil.rmtree(root, ignore_errors=True)
            parent = os.path.dirname(root)
            try:
                if not os.listdir(parent):
                    os.rmdir(parent)
            except OSError:
                pass
        st = self._pstate(pid)
        st.pop("hidden", None)
        st.pop("hidden_shows", None)
        log.info("VOD provider %s: %d scanned titles of the earlier layout removed from Channels DVR", pid, len(ids))

    # -- sync -------------------------------------------------------------------------------------------------------
    def sync(self, provider_id):
        """Bring one provider's items and their labels up to date. Never raises."""
        pid = str(provider_id)
        with self._lock:
            started = time.time()
            st = self._pstate(pid)
            try:
                self._sync(pid)
                st.update(error="", last_sync=started)
            except _Preempted:
                # Hand-picks came in: they go first (run_once takes urgent providers first), then this carries on.
                # Not an error, and not a finished sync.
                log.info("VOD provider %s: new hand-picks first; the rest carries on right after them", pid)
                self._wanted.add(pid)
                self._preempted = True
                self._wake.set()
            except Exception as exc:  # noqa: BLE001 - a VOD sync must never take coax down
                from app.providers.net import redact
                cfg = self.store.get()
                provider = next((p for p in cfg.get("providers") or [] if p.get("id") == pid), {})
                message = redact(getattr(exc, "message", None) or str(exc),
                                 [l.get("password") or "" for l in provider.get("lines") or []])
                log.warning("VOD sync of provider %s failed: %s", pid, message)
                st.update(error=message, last_try=started)
            finally:
                self.running.pop(pid, None)
                self._save_state()
        self._match_wake.set()

    def _sync(self, pid):
        from app.providers import vod as vodcat, catalog
        self._urgent.discard(pid)   # this run starts with every pick there is now
        cfg = self.store.get()
        provider = next((p for p in cfg.get("providers") or [] if p.get("id") == pid), None)
        movie_groups, series_groups = selected(provider or {})
        if provider is None or not (movie_groups or series_groups):
            self.remove(pid, cfg)
            return
        if provider.get("enabled", True) is False:
            return   # switched off is a pause: the library stays (watch state, resume), nothing is fetched
        # The catalog first: the On demand page lists the available groups' titles even when nothing is picked.
        self.running[pid] = "reading the provider's movies and series"
        vod = vodcat.load(pid)
        hours = vod_hours(provider)
        age = catalog.age_hours(vod) if vod else None
        if (provider.get("type") or "xtream") == "xtream" and \
                (vod is None or age is None or (hours is not None and age >= hours)):
            vod = vodcat.refresh(provider)
        all_m, all_s = add_all(provider)
        pick_m, pick_s = picks(provider)
        if not (all_m or all_s or pick_m or pick_s):
            self._pstate(pid).pop("continue_at", None)   # no episode lists left to read for nothing chosen
            self._pstate(pid).pop("series_left", None)
            if self.state.get(pid, {}).get("files") or self.state.get(pid, {}).get("collections"):
                self.remove(pid, cfg)   # the last title was taken out: clear Channels DVR and the files
            return
        if vod is None:
            # Missing/unreadable cached catalog (non-Xtream providers have no refresh here):
            # publishing an empty plan would delete the whole DVR library. Keep it, retry later.
            # Below the no-picks cleanup, which needs no catalog and must still run.
            raise RuntimeError("provider %s VOD catalog is missing or unreadable; keeping the library" % pid)
        ok, why = imports_ready(self.imports_dir)
        if not ok:
            raise RuntimeError(why)
        base = re.sub("[\ud800-\udfff]", "", ((cfg.get("server") or {}).get("base_url") or "").strip().rstrip("/"))
        if not base:
            raise RuntimeError("set coax's Base URL in Settings first: the Stream Files point at it")
        self._migrate(cfg, pid)
        if self._respect_deletions(cfg, provider):
            cfg = self.store.get()   # picks the user deleted in Channels DVR are no longer picked
            provider = next((p for p in cfg.get("providers") or [] if p.get("id") == pid), provider)
            pick_m, pick_s = picks(provider)
        wanted, avail = set(all_s), set(series_groups)
        # Picked shows first (they go to Channels DVR before any Add all backlog), then newest first (the panel's
        # last_modified): recently added and airing shows land in the first batch.
        shows = sorted((s for s in vod.get("series") or [] if wanted.intersection(s.get("groups") or [])
                        or (str(s.get("id")) in pick_s and avail.intersection(s.get("groups") or []))),
                       key=lambda s: (str(s.get("id")) not in pick_s, -_number(s.get("modified"))))
        st = self._pstate(pid)
        known = vodcat.episodes_for(provider, shows, fetch=False) if shows else {}
        # A picked show's episodes are read now (a few calls), so it does not wait for the next batch.
        picked_shows = [s for s in shows if str(s.get("id")) in pick_s and not known.get(s["id"])]
        if picked_shows:
            self.running[pid] = "reading the episodes of hand-picked shows"
            known.update(vodcat.episodes_for(provider, picked_shows, max_fetch=50))
        # Movies first: the movies and every show whose episodes are already known go to Channels DVR now, before
        # any episode list is asked for (that can take half an hour on a big catalog).
        self._publish(cfg, provider, vod, known, base)
        # Then the episode lists, in batches: each batch goes to Channels DVR as soon as it is read.
        spent, info = 0.0, {}
        while shows and spent < EPISODE_BUDGET and not self._stop.is_set():
            if self._urgent:
                raise _Preempted()
            started = time.monotonic()

            def progress(done, total):
                self.running[pid] = "reading episodes (%d of %d series)" % (done, total)
            info = {}
            # The cache keeps every series the provider still lists, not only Channels DVR's: Plex and Jellyfin read
            # theirs into the same file, and dropping them would have each read them again.
            episodes = vodcat.episodes_for(provider, shows, progress=progress, max_fetch=BATCH_SERIES, info=info,
                                           deadline=started + min(BATCH_SECONDS, EPISODE_BUDGET - spent),
                                           keep={s.get("id") for s in vod.get("series") or []})
            spent += time.monotonic() - started
            if info.get("fetched"):
                self._publish(cfg, provider, vod, episodes, base)
            if not info.get("left") or info.get("throttled") or not info.get("fetched"):
                break
        st.pop("continue_at", None)   # cleared only now: a sync that stops early keeps the backlog's date
        st.pop("series_left", None)
        if info.get("left"):
            # Not done: carry on soon rather than at the next daily refresh; a throttling panel gets an hour's rest.
            wait = THROTTLE_WAIT if info.get("throttled") else CONTINUE_AFTER
            st.update(continue_at=time.time() + wait, series_left=info["left"])
            log.info("VOD provider %s: %d series still to read; the next batch in %d minutes", pid, info["left"],
                     wait // 60)

    def _publish(self, cfg, provider, vod, episodes, base):
        """Write the files for what is known now, create their items in Channels DVR, bring their labels up to date."""
        pid = provider["id"]
        pl = plan(provider, vod, episodes, base, keep=self._pstate(pid).get("where") or {})
        self._titles.update(pl.titles)
        st = self._pstate(pid)
        if _dvr_on(cfg):
            self._adopt(cfg, pid, pl)   # adds that timed out: take in what Channels DVR made, before adding anything
            # Hand-picks first, before rewriting every Stream File and before any removal: on a big library both
            # take a long time, and a title picked for tonight must not wait for them.
            unsure = st.get("uncertain") or {}   # still being looked for: never added meanwhile
            first = [rel for rel in pl.files if rel in pl.picked and rel not in st["files"] and rel not in unsure]
            tried = set(first)
            if first:
                self.running[pid] = "adding hand-picked titles to Channels DVR (0 of %d)" % len(first)
                try:
                    for rel in first:
                        self._write_one(rel, pl.files[rel])
                    self._create(cfg, pid, pl, first)
                except _Preempted:
                    raise
                except Exception as exc:  # noqa: BLE001 - the rest of the sync still writes the files and reports
                    log.warning("VOD provider %s: hand-picked titles not added yet: %s", pid, exc)
                finally:
                    self._note_present(pid, pl)
        else:
            tried = set()
        self.running[pid] = "writing Stream Files"
        written, _deleted = self._write(pid, pl.files)
        st = self._pstate(pid)
        st.update(movies=sum(1 for r in pl.files if r.startswith("Movies/")),
                  episodes=sum(1 for r in pl.files if r.startswith("TV/")), shows=len(pl.shows))
        from app.providers import catalog
        catalog.atomic_write_json(self._titles_path(pid), {"%s:%s" % key: name for key, name in pl.titles.items()})
        if not _dvr_on(cfg):
            st["dvr_note"] = ("Channels DVR is switched off in Settings, Outputs." if (cfg.get("channels_dvr") or {}).get("url")
                              else "Set the Channels DVR URL in Settings so coax can add the titles to it.")
            log.info("VOD provider %s: %d movies, %d episodes of %d shows written (%d new); Channels DVR not set or switched off", pid,
                     st["movies"], st["episodes"], st["shows"], written)
            return
        st.pop("dvr_note", None)
        removed = self._drop_missing(cfg, pid, pl)
        # Newest first, so what the provider added last is in the library first (movies before episodes: _create).
        new = [rel for rel in pl.files if rel not in st["files"] and rel not in (st.get("uncertain") or {})]
        new.sort(key=lambda r: -(pl.meta[r].get("added") or 0))
        picked = [rel for rel in new if rel in pl.picked and rel not in tried]   # tried above: next sync again
        rest = [rel for rel in new if rel not in pl.picked]
        started = time.monotonic()
        try:
            if picked:   # hand-picks never wait behind an Add all import
                self.running[pid] = "adding hand-picked titles to Channels DVR (0 of %d)" % len(picked)
                self._create(cfg, pid, pl, picked)
            if rest:
                self.running[pid] = "adding to Channels DVR (0 of %d)" % len(rest)
                self._create(cfg, pid, pl, rest, preemptible=True)
        finally:
            self._note_present(pid, pl)
            src = st.setdefault("src", {})
            made = set(new)
            with self._state_lock:
                for rel in pl.files:
                    if rel in st["files"] and (rel in made or rel not in src):
                        src[rel] = _source(pl.files[rel])
        self._visibility(cfg, pid, pl)
        log.info("VOD provider %s: %d movies, %d episodes of %d shows; %d added to Channels DVR in %.0fs, %d removed",
                 pid, st["movies"], st["episodes"], st["shows"], sum(1 for r in new if st["files"].get(r)),
                 time.monotonic() - started, removed)
        self._labels(cfg, provider, pl)
        self._save_state()
        self._match_wake.set()

    def _note_present(self, pid, pl):
        """Which titles are in Channels DVR now ("m:<id>", "s:<id>"), for the On demand page's Content list."""
        st = self._pstate(pid)
        with self._state_lock:
            st["present"] = sorted(k for k, v in pl.present.items()
                                   if (st["files"].get(v) if k.startswith("m:") else v in st["groups"]))
            # Where each hand-pick lives, so one deleted in Channels DVR can be forgotten (_respect_deletions).
            st["where"] = {k: (pl.present[k] if k.startswith("m:") else pl.folders.get(pl.present[k], ""))
                           for k in pl.picked_keys if k in pl.present}

    def present(self, pid):
        """The set of "m:<id>" / "s:<id>" keys of a provider's titles that are in Channels DVR."""
        return set((self.state.get(str(pid)) or {}).get("present") or [])

    def _same_dvr(self, cfg, st, picks, provider=None):
        """True when Channels DVR still holds items coax made that are not hand-picks (an Add all title, checked by
        its own path, not just its id: another DVR has items with the same ids): then picks it has never heard of were
        really deleted (and the trash emptied). Two matches are required when two or more non-pick files exist
        to check (one stray file coax made on this DVR long ago must not defeat the another-DVR guard for picks
        made elsewhere); with only one candidate, its match is the evidence there is. (Dec 2026 review)"""
        where = st.get("where") or {}
        spots = [w for w in (where.get(k) for k in picks) if w]
        candidates = [(rel, fid) for rel, fid in (st.get("files") or {}).items()
                      if not any(rel == w or (w.endswith("/") and rel.startswith(w)) for w in spots)]
        # Two matches when two or more non-pick files exist to check (Dec 2026 review): one stray file coax
        # made on this DVR long ago must not defeat the another-DVR guard when a whole library could speak.
        # With only one candidate there is nothing stronger to require: it is the same-DVR evidence available.
        need = 2 if len(candidates) >= 2 else 1
        found = 0
        for rel, fid in candidates[:5]:
            try:
                item = self._call(cfg, "GET", "/dvr/files/%s" % fid)
            except Exception:  # noqa: BLE001 - not known (or not reachable): try the next one
                continue
            if isinstance(item, dict) and not item.get("Deleted") and item.get("Path") == rel.split("/", 1)[-1]:
                found += 1
                if found >= need:
                    return True   # our own non-picks live here: this is the same DVR
        return False   # only hand-picks, all unknown: keep them (it may be another Channels DVR)

    def _respect_deletions(self, cfg, provider):
        """A hand-picked title the user deleted inside Channels DVR is no longer picked (it is never added back).
        True when a pick was dropped. Add all titles keep their old behavior: coax does not re-add what was deleted."""
        pid = provider["id"]
        st = self._pstate(pid)
        pick_m, pick_s = picks(provider)
        if not (pick_m or pick_s) or not _dvr_on(cfg):
            return False
        from app import channels_dvr
        present = {}
        for key in (st.get("present") or []):
            kind, _sep, ident = key.partition(":")
            if (kind == "m" and ident in pick_m) or (kind == "s" and ident in pick_s):
                present[key] = ident
        if not present:
            return False
        where = st.get("where") or {}   # "m:<id>" -> movie path, "s:<id>" -> the show's folder path prefix
        # A few hundred a sync, in turn: a provider with thousands of picks must not mean thousands of calls.
        keys = sorted(present)
        start = int(st.get("check_from") or 0) % len(keys)
        keys = (keys[start:] + keys[:start])[:DELETION_CHECKS]
        st["check_from"] = start + len(keys)
        gone, unknown = [], []   # unknown: the DVR has never heard of it (404), unlike a title in its trash

        def check(key):
            kind, ident = key.split(":", 1)
            try:
                if kind == "m":
                    fid = st["files"].get(where.get(key) or "")
                    if not fid:
                        return
                    item = self._call(cfg, "GET", "/dvr/files/%s" % fid)
                else:
                    # The show itself, never its episodes: someone who deletes each episode after watching it
                    # still wants the next ones.
                    item = self._call(cfg, "GET", "/dvr/groups/%s" % group_id(pid, ident))
            except channels_dvr.DvrError as exc:
                if "answered 404 " in str(exc):
                    gone.append(key)
                    unknown.append(key)
                return
            except Exception:  # noqa: BLE001 - unknown: keep the pick
                return
            if isinstance(item, dict) and item.get("Deleted"):
                gone.append(key)
        self._pool(CREATE_WORKERS, check, keys)
        if not gone:
            return False
        if len(unknown) >= 3 and len(unknown) * 2 > len(keys) and not self._same_dvr(cfg, st, set(present), provider):
            # Most picks gone at once is not the user deleting titles: the DVR server URL points at another (or a
            # rebuilt) Channels DVR, or something in front of it answers 404. Keep every pick.
            log.warning("VOD provider %s: Channels DVR does not know %d of %d hand-picked titles checked; keeping "
                        "them (is the DVR server URL right?)", pid, len(unknown), len(keys))
            return False
        gone_m = {k[2:] for k in gone if k.startswith("m:")}
        gone_s = {k[2:] for k in gone if k.startswith("s:")}

        def mutate(c):
            for p in c.get("providers") or []:
                if p.get("id") == pid and isinstance(p.get("vod"), dict):
                    vod = materialize(p["vod"])
                    vod["picks"] = {"movies": [i for i in vod["picks"].get("movies") or [] if str(i) not in gone_m],
                                    "series": [i for i in vod["picks"].get("series") or [] if str(i) not in gone_s]}
                    p["vod"] = vod
        self.store.update(mutate)
        # Forget them here too: they are gone from Channels DVR, so nothing must try to delete them again, and a
        # later pick of the same title adds it afresh.
        with self._state_lock:
            for key in gone:
                spot = where.pop(key, "") or ""
                if key.startswith("m:"):
                    fid = st["files"].pop(spot, None)
                    (st.get("src") or {}).pop(spot, None)
                    if fid:
                        st["todo"].pop("f:" + str(fid), None)
                else:
                    gid = group_id(pid, key[2:])
                    st["groups"].pop(gid, None)
                    st["todo"].pop("g:" + gid, None)
                    for rel in [r for r in st["files"] if spot and r.startswith(spot)]:
                        st["todo"].pop("f:" + str(st["files"].pop(rel)), None)
                        (st.get("src") or {}).pop(rel, None)
            st["where"] = where
            st["present"] = [k for k in st.get("present") or [] if k not in set(gone)]
        log.info("VOD provider %s: %d hand-picked titles were deleted in Channels DVR; they are no longer picked",
                 pid, len(gone))
        return True

    def remove(self, pid, cfg=None):
        """Take a provider's VOD out of the DVR: its items, shows, files, and an earlier version's collections and
        section."""
        cfg = cfg or self.store.get()
        pid = str(pid)
        self._urgent.discard(pid)
        st = self.state.get(pid)
        has_dvr = bool(((cfg.get("channels_dvr") or {}).get("url") or "").strip())
        leftover = None
        if st and has_dvr:
            # In batches, yielding to new hand-picks on any provider: the rest goes on the next run. Every item is
            # tried once per run, so a few that will not delete never hold up the others.
            st["present"] = []   # nothing of this provider is chosen any more: the page shows none of it
            files = st.setdefault("files", {})
            todo = list(files.items())
            failed = 0
            for start in range(0, len(todo), REMOVE_BATCH):
                if start and self._urgent:
                    self._save_state()
                    raise _Preempted()
                chunk = todo[start:start + REMOVE_BATCH]
                self.running[pid] = "removing titles from Channels DVR (%d left)" % (len(todo) - start)
                done = self._pool(CREATE_WORKERS, lambda item: self._delete_file(cfg, item[1]), chunk)
                with self._state_lock:
                    for (rel, fid), ok in zip(chunk, done):
                        if ok is True:
                            files.pop(rel, None)
                        else:
                            failed += 1
            if failed:
                st["last_try"] = time.time()
                self._save_state()
                raise RuntimeError("%d titles could not be removed from Channels DVR; coax tries again in 10 minutes"
                                   % failed)
            failed_groups = {}
            try:
                for gid, gval in (st.get("groups") or {}).items():
                    try:
                        self._call(cfg, "DELETE", "/dvr/groups/%s" % gid)
                    except Exception as exc:  # noqa: BLE001
                        if "answered 404 " not in str(exc):
                            failed_groups[gid] = gval   # kept in the leftover state: retried next run
                self._drop_collections(cfg, st)
            except Exception as exc:  # noqa: BLE001
                log.warning("VOD: could not remove provider %s from Channels DVR: %s", pid, exc)
            if failed_groups or st.get("collections") or st.get("section"):
                leftover = {"last_try": time.time()}
                if failed_groups:
                    leftover["groups"] = failed_groups
                if st.get("collections"):
                    leftover["collections"] = st.get("collections")
                if st.get("section"):
                    leftover["section"] = st.get("section")
        deleted = []
        if os.path.isdir(self.imports_dir):
            _written, deleted = self._write(pid, {})
            if has_dvr or not st:
                self._migrate(cfg, pid)
        if st or deleted:
            log.info("VOD provider %s removed from Channels DVR (%d items)", pid,
                     len((st or {}).get("files") or {}) or len(deleted))
        self.state.pop(pid, None)
        if leftover:
            self.state[pid] = leftover
            self._save_state()

    # -- schedule ---------------------------------------------------------------------------------------------------
    def request(self, provider_id=None, urgent=False):
        """Sync one provider (or every provider) soon. `urgent` (new hand-picks): a running Add all import of that
        provider stops between titles and the sync starts over with the picks first."""
        cfg = self.store.get()
        ids = [provider_id] if provider_id else [p["id"] for p in cfg.get("providers") or []]
        self._wanted.update(str(i) for i in ids)
        if urgent and provider_id:
            self._urgent.add(str(provider_id))
        self._wake.set()

    def _due(self, provider):
        movie_groups, series_groups = selected(provider)
        st = self.state.get(provider["id"]) or {}
        if not (movie_groups or series_groups):
            # every group made unavailable: clean up (again after 10 minutes if some titles would not go)
            return bool(st) and time.time() - (st.get("last_try") or 0) >= 600
        if provider.get("enabled", True) is False:
            return False   # switched off is a pause: its sync does nothing, so nothing is ever due (Sync now aside)
        all_m, all_s = add_all(provider)
        pick_m, pick_s = picks(provider)
        if st.get("files") and not (all_m or all_s or pick_m or pick_s) and provider.get("enabled", True) is not False:
            # nothing chosen any more but titles still in Channels DVR (some would not go): try again in a while
            return time.time() - (st.get("last_try") or 0) >= 600
        if st.get("continue_at") and time.time() >= st["continue_at"] and \
                time.time() - (st.get("last_try") or 0) >= 600:
            return True   # episode lists still to read
        if st.get("files") and "present" not in st and provider.get("enabled", True) is not False and \
                time.time() - (st.get("last_try") or 0) >= 600:
            return True   # an older build's library: learn which titles are in Channels DVR for the On demand page
        from app.providers import vod as vodcat
        if (provider.get("type") or "xtream") == "xtream" and provider.get("enabled", True) is not False and \
                not st.get("last_sync") and not os.path.exists(vodcat.cache_path(provider["id"])) and \
                time.time() - (st.get("last_try") or 0) >= 600:
            return True   # the provider's list was never read: the On demand page has nothing to show without it
        if (os.path.isdir(os.path.join(self.imports_dir, "Movies", OLD_SUBDIR, provider["id"])) or
                os.path.isdir(os.path.join(self.imports_dir, "TV", OLD_SUBDIR, provider["id"]))) and \
                time.time() - (st.get("last_try") or 0) >= 600:
            return True   # the earlier layout is still there: move over now
        hours = vod_hours(provider)
        if hours is None:
            return False   # manual: Save and Sync now only
        last = max(st.get("last_sync") or 0, st.get("last_try") or 0)
        return time.time() - last >= hours * 3600

    def run_once(self):
        cfg = self.store.get()
        wanted, self._wanted = self._wanted, set()
        known = set()
        self._preempted = False
        configured = {p.get("id") for p in cfg.get("providers") or []}
        for pid in self._urgent - configured:   # the difference is taken at once; request() may add meanwhile
            self._urgent.discard(pid)
        providers = sorted(cfg.get("providers") or [], key=lambda p: p["id"] not in self._urgent)
        for index, provider in enumerate(providers):
            known.add(provider["id"])
            if self._stop.is_set():
                return
            if provider["id"] in wanted or provider["id"] in self._urgent or self._due(provider):
                self.sync(provider["id"])
            if self._preempted:   # new picks somewhere: start over with them first
                self._wanted.update(wanted)
                self._wanted.update(p["id"] for p in providers[index + 1:] if self._due(p))
                return
        for pid in [p for p in self.state if p not in known]:   # a deleted provider
            with self._lock:
                if time.time() - (self.state.get(pid, {}).get("last_try") or 0) < 600:
                    continue   # some titles would not go: try again in a while
                try:
                    self.remove(pid, cfg)
                except _Preempted:
                    return   # new picks first; the removal carries on next run
                except Exception as exc:  # noqa: BLE001 - a deleted provider's leftovers never stop the loop
                    log.warning("VOD: removing deleted provider %s: %s", pid, exc)
                    continue
                finally:
                    self.running.pop(pid, None)
                self._save_state()
            from app.providers import vod as vodcat
            vodcat.forget(pid)

    def start(self):
        def loop():
            while not self._stop.is_set():
                try:
                    self.run_once()
                except Exception:  # noqa: BLE001
                    log.exception("VOD scheduler pass failed")
                self._wake.wait(TICK_SECONDS)
                self._wake.clear()

        def matcher():
            while not self._stop.is_set():
                try:
                    busy = self.match_pending(limit=MATCH_WORKERS * 50)
                except Exception:  # noqa: BLE001
                    log.exception("VOD TMDB matching pass failed")
                    busy = 0
                if not busy:
                    self._match_wake.wait(TICK_SECONDS)
                    self._match_wake.clear()
        self._thread = threading.Thread(target=loop, name="vod", daemon=True)
        self._thread.start()
        self._matcher = threading.Thread(target=matcher, name="vod-match", daemon=True)
        self._matcher.start()
        return self

    def stop(self):
        self._stop.set()
        self._wake.set()
        self._match_wake.set()
