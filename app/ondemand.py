"""The On demand page: the available groups' titles (Catalog), what goes to Channels DVR (Content), and the
unsaved changes (the draft).

No database: the catalog is the provider's own cached movie and series lists (app.providers.vod), read once into
memory per provider and read again only when the provider's list file changes. The Content list is that catalog
seen through the provider's choices (Add all groups and hand-picks, in config.json) and the library's record of
what is already in Channels DVR (vod-state.json). The draft is one small JSON file, like the Channels page's held
Auto-match suggestions: kept on the server until Save or Dismiss, versioned so a stale tab cannot save over it.
"""

import json
import os
import re
import sys
import threading
import time
import unicodedata

from app import config as configmod
from app import vod as vodlib

_ARTICLE = re.compile(r"^(the|a|an)\s+")
_NOT_WORD = re.compile(r"[^0-9a-z]+")

MAX_LIMIT = 500


def norm(text):
    """Search form: lower case, no accents or punctuation, no leading 'The', 'A' or 'An'."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(c for c in text if not unicodedata.combining(c)).lower()
    text = " ".join(_NOT_WORD.sub(" ", text).split())
    return _ARTICLE.sub("", text)


def query_words(text):
    """A search box's words, in the same form (a leading article is dropped, so 'the heat' finds 'Heat')."""
    return norm(text).split()


class Title:
    """One copy of a title in a provider's catalog. Kept small: a big provider lists well over 100,000 of them."""
    __slots__ = ("kind", "id", "name", "year", "groups", "quality", "hay", "added", "dup")

    def __init__(self, kind, item, name, year, added):
        self.kind = kind                       # "m" movie, "s" series
        self.id = str(item.get("id"))
        self.name = name
        self.year = sys.intern(year or "")
        self.groups = tuple(sys.intern(g) for g in item.get("groups") or ())   # a few names shared by all titles
        self.quality = vodlib.quality(item.get("name"), self.groups)
        self.hay = ("%s %s" % (norm(name), self.year)).strip()
        self.added = added
        # The plan's own name for the title (two copies with one name are one title in Channels DVR), as a hash.
        self.dup = hash(vodlib.safe_name("%s (%s)" % (name, year) if year else name).lower())

    @property
    def key(self):
        return "%s:%s" % (self.kind, self.id)


class Catalogs:
    """Each provider's titles in memory, read again when its list file changes."""

    def __init__(self):
        self._lock = threading.Lock()
        self._building = {}   # pid -> lock: one read of a provider's list at a time (it is tens of megabytes)
        self._by_pid = {}     # pid -> ((mtime, size), [Title], {key: Title})

    def get(self, pid):
        from app.providers import vod as vodcat
        path = vodcat.cache_path(pid)
        with self._lock:
            building = self._building.setdefault(pid, threading.Lock())
        with building:
            try:
                st = os.stat(path)
                stamp = (st.st_mtime, st.st_size)
            except OSError:
                stamp = None
            with self._lock:
                hit = self._by_pid.get(pid)
            if hit and hit[0] == stamp:
                return hit[1], hit[2]
            return self._build(pid, stamp, vodcat)

    def _build(self, pid, stamp, vodcat):
        vod = vodcat.load(pid) if stamp else None
        titles = []
        for movie in (vod or {}).get("movies") or []:
            if movie.get("id") is None:
                continue
            name, year = vodcat.title_year(movie.get("name"), movie.get("year"))
            titles.append(Title("m", movie, name, year, movie.get("added") or 0))
        for show in (vod or {}).get("series") or []:
            if show.get("id") is None:
                continue
            name, year = vodcat.title_year(show.get("name"), show.get("year") or "")
            titles.append(Title("s", show, name, year, show.get("modified") or 0))
        titles.sort(key=lambda t: -(_num(t.added)))   # newest first
        by_key = {t.key: t for t in titles}
        with self._lock:
            self._by_pid[pid] = (stamp, titles, by_key)
        return titles, by_key

    def forget(self, pid):
        with self._lock:
            self._by_pid.pop(pid, None)


def _num(value):
    try:
        got = float(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0.0
    return got if abs(got) < 1e15 else 0.0   # finite only (inf/nan sort poison)


DESTS = ("channels", "plex", "jellyfin", "emby")

# Where each destination keeps its choices in provider["vod"]: (Add all groups, hand-picks).
_FIELDS = {"channels": ("all", "picks"), "plex": ("plex_all", "plex_picks"),
           "jellyfin": ("jellyfin_all", "jellyfin_picks"), "emby": ("emby_all", "emby_picks")}

# Each destination's reader of those choices in app/vod.py: (Add all groups, hand-picks).
_READERS = {"channels": (vodlib.add_all, vodlib.picks), "plex": (vodlib.plex_all, vodlib.plex_picks),
            "jellyfin": (vodlib.jellyfin_all, vodlib.jellyfin_picks),
            "emby": (vodlib.emby_all, vodlib.emby_picks)}

# The name of each destination in notes and the log.
LABELS = {"channels": "Channels DVR", "plex": "Plex", "jellyfin": "Jellyfin", "emby": "Emby"}


def dest_on(cfg, dest):
    """Whether a destination takes titles now: Channels DVR unless switched off, Plex when PLEX=1, Jellyfin and Emby
    when switched on in Settings."""
    if dest == "plex":
        return configmod.plex_available()
    if dest in ("jellyfin", "emby"):
        return bool((cfg.get(dest) or {}).get("enabled"))
    return (cfg.get("channels_dvr") or {}).get("enabled", True) is not False


class Choices:
    """One provider's choices for one destination, read from its config: available groups (shared by all),
    Add all groups, hand-picks. Channels DVR, coax's Plex server, Jellyfin and Emby are chosen apart: a title can
    go to any of them."""

    def __init__(self, provider, dest="channels", cfg=None):
        """`cfg` given: Jellyfin or Emby switched off in it chooses nothing, like Plex with PLEX not set."""
        m, s = vodlib.selected(provider)
        self.avail = {"m": set(m), "s": set(s)}
        read_all, read_picks = _READERS[dest]
        am, as_ = read_all(provider)
        pm, ps = read_picks(provider)
        if not dest_on(cfg if cfg is not None else {dest: {"enabled": True}}, dest):
            am, as_, pm, ps = (), (), type(pm)(), type(ps)()   # the destination is off: nothing is chosen for it
        self.all = {"m": set(am), "s": set(as_)}
        self.picks = {"m": pm, "s": ps}

    def offered(self, t):
        """In an available group: the Catalog lists it."""
        return bool(self.avail[t.kind].intersection(t.groups))

    def via(self, t):
        """'all' (an Add all group carries it), 'pick' (hand-picked) or '' (not chosen)."""
        if self.all[t.kind].intersection(t.groups):
            return "all"
        if t.id in self.picks[t.kind] and self.offered(t):
            return "pick"
        return ""


def wanted_counts(titles, choices, extra=()):
    """How many separate copies of each title go to Channels DVR: {dup name: count}. Add all copies of one title
    are one copy (the plan files them as one); each hand-pick of another copy is one more. `extra`: Titles the
    draft adds."""
    seen_all, counts = set(), {}
    for t in titles:
        via = choices.via(t)
        if via == "all":
            if t.dup in seen_all:
                continue
            seen_all.add(t.dup)
        elif via != "pick":
            continue
        counts[t.dup] = counts.get(t.dup, 0) + 1
    for t in extra:
        counts[t.dup] = counts.get(t.dup, 0) + 1
    return counts


def matches(t, kind, group, words):
    if kind and t.kind != kind:
        return False
    if group and group not in t.groups:
        return False
    return all(w in t.hay for w in words)


def row(pid, t, choices, present, counts, draft, plex_choices=None, plex_draft=None, jellyfin_choices=None,
        jellyfin_draft=None, emby_choices=None, emby_draft=None):
    via = choices.via(t)
    change = draft.get(t.key, "")
    in_dvr = t.key in present
    wanted = bool(via)
    n = counts.get(t.dup, 0)
    plex_via = plex_choices.via(t) if plex_choices is not None else ""
    jellyfin_via = jellyfin_choices.via(t) if jellyfin_choices is not None else ""
    emby_via = emby_choices.via(t) if emby_choices is not None else ""
    return {
        "provider": pid, "key": t.key, "kind": "movie" if t.kind == "m" else "series", "id": t.id,
        "name": t.name, "year": t.year, "groups": list(t.groups), "quality": t.quality,
        "via": via,                                    # all | pick | ""
        "in_channels": in_dvr and wanted,
        "pending": wanted and not in_dvr,              # chosen and saved, on its way to Channels DVR
        "draft": change,                               # add | remove | "" (unsaved)
        # Another copy of the same title is (or will be) in Channels DVR as well.
        "duplicate": (n >= 2 and wanted and change != "remove") or (change == "add" and n >= 2),
        # Plex: nothing is imported, so a saved choice is in coax's Plex server at once.
        "plex_via": plex_via,                          # all | pick | ""
        "in_plex": bool(plex_via),
        "plex_pick": plex_via == "pick",
        "plex_draft": (plex_draft or {}).get(t.key, ""),
        # Jellyfin: chosen is written to its folder by the next sync (seconds), so it counts as in Jellyfin too.
        "jellyfin_via": jellyfin_via,                  # all | pick | ""
        "in_jellyfin": bool(jellyfin_via),
        "jellyfin_pick": jellyfin_via == "pick",
        "jellyfin_draft": (jellyfin_draft or {}).get(t.key, ""),
        # Emby: the same as Jellyfin.
        "emby_via": emby_via,
        "in_emby": bool(emby_via),
        "emby_pick": emby_via == "pick",
        "emby_draft": (emby_draft or {}).get(t.key, ""),
        "added": t.added,
    }


# Where each destination's unsaved changes live in the draft file ("pending" is Channels DVR's, the first one).
DRAFT_KEYS = {"channels": "pending", "plex": "plex", "jellyfin": "jellyfin", "emby": "emby"}


class Draft:
    """The unsaved changes of the On demand page, on disk until Save or Dismiss. Each destination has its own
    changes, so one title can be added to Channels DVR, Plex, Jellyfin and Emby, or to some of them.

    {"rev": n, "pending": {provider id: {"m:<id>" | "s:<id>": "add" | "remove"}} (Channels DVR),
     "plex": {the same, for coax's Plex server}, "jellyfin": {the same, for Jellyfin},
     "emby": {the same, for Emby}, "saved_at": iso}"""

    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "ondemand-draft.json")
        self.lock = threading.Lock()
        self.data = self._read()

    def _read(self):
        try:
            with open(self.path, "rb") as handle:
                data = json.loads(handle.read() or b"{}")
        except FileNotFoundError:
            return {"rev": 0, "pending": {}}
        except (OSError, ValueError):
            return {"rev": 0, "pending": {}}
        if not isinstance(data, dict) or not isinstance(data.get("pending"), dict) or \
                not isinstance(data.get("rev", 0), int) or isinstance(data.get("rev"), bool):
            return {"rev": 0, "pending": {}}
        for key in ("plex", "jellyfin", "emby"):
            if not isinstance(data.get(key), dict):
                data[key] = {}   # a draft written before that destination
        return data

    def changes(self, dest):
        """The stored changes for one destination (the caller holds the lock)."""
        return self.data.get(DRAFT_KEYS[dest]) or {}

    def write(self, pending, saved_at, plex=None, jellyfin=None, emby=None):
        """Store a new version (the caller holds the lock). `plex`, `jellyfin` or `emby` None keeps that
        destination's stored changes."""
        data = {"rev": self.data.get("rev", 0) + 1, "pending": pending,
                "plex": (self.data.get("plex") or {}) if plex is None else plex,
                "jellyfin": (self.data.get("jellyfin") or {}) if jellyfin is None else jellyfin,
                "emby": (self.data.get("emby") or {}) if emby is None else emby,
                "saved_at": saved_at}
        configmod.atomic_write(self.path, json.dumps(data).encode())
        self.data = data
        return data

    def write_dest(self, dest, changes, saved_at):
        """Store a new version with one destination's changes replaced, the others kept (the caller holds the
        lock)."""
        if dest == "channels":
            return self.write(changes, saved_at)
        return self.write(self.changes("channels"), saved_at, **{DRAFT_KEYS[dest]: changes})


KEY = re.compile(r"^[ms]:[A-Za-z0-9_.-]{1,64}$")
PID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def valid_pending(pending):
    if not isinstance(pending, dict):
        return False
    for pid, changes in pending.items():
        if not PID.match(str(pid)) or not isinstance(changes, dict):
            return False
        for key, change in changes.items():
            if not KEY.match(str(key)) or change not in ("add", "remove"):
                return False
    return True


def tidy(pending, cfg, catalogs, dest="channels"):
    """The draft as it can still be saved: changes to titles the provider no longer offers (gone from its list, or
    their group no longer available), adds of titles already chosen and removes of titles not chosen are dropped.
    `dest` says whose choices the changes are measured against. Returns (pending, notes): notes say what was
    dropped and why."""
    out, gone, unavailable, done = {}, 0, 0, 0
    providers = {p.get("id"): p for p in cfg.get("providers") or []}
    for pid, changes in (pending or {}).items():
        provider = providers.get(pid)
        if provider is None:
            gone += len(changes)
            continue
        _titles, by_key = catalogs.get(pid)
        choices = Choices(provider, dest, cfg)
        kept = {}
        for key, change in changes.items():
            t = by_key.get(key)
            if t is None:
                gone += 1
                continue
            if not choices.offered(t):
                unavailable += 1
                continue
            via = choices.via(t)
            if (change == "add" and via) or (change == "remove" and via != "pick"):
                done += 1   # already so (saved elsewhere, or an Add all group took the title in)
                continue
            kept[key] = change
        if kept:
            out[pid] = kept
    notes = []
    if gone:
        notes.append("%d unsaved %s dropped: the provider no longer offers %s." % (
            gone, "change was" if gone == 1 else "changes were", "that title" if gone == 1 else "those titles"))
    if unavailable:
        notes.append("%d unsaved %s dropped: %s no longer available (Providers page)." % (
            unavailable, "change was" if unavailable == 1 else "changes were",
            "its group is" if unavailable == 1 else "their groups are"))
    if done:
        notes.append("%d unsaved %s no longer needed (already in place)." % (
            done, "change is" if done == 1 else "changes are"))
    return out, notes


def apply(cfg, pending, dest="channels"):
    """Write a draft's adds and removes into the providers' hand-picks for `dest` (in place). Returns {pid: (added,
    removed)}."""
    field = _FIELDS[dest][1]
    result = {}
    for provider in cfg.get("providers") or []:
        changes = pending.get(provider.get("id")) or {}
        if not changes:
            continue
        vod = vodlib.materialize(provider.get("vod"))
        picks = {"m": [str(i) for i in vod[field].get("movies") or []],
                 "s": [str(i) for i in vod[field].get("series") or []]}
        have = {"m": set(picks["m"]), "s": set(picks["s"])}
        dropped = {"m": set(), "s": set()}
        added = removed = 0
        for key, change in changes.items():
            kind, ident = key.split(":", 1)
            if change == "add" and ident not in have[kind]:
                picks[kind].append(ident)
                have[kind].add(ident)
                added += 1
            elif change == "remove" and ident in have[kind]:
                have[kind].discard(ident)
                dropped[kind].add(ident)
                removed += 1
        vod[field] = {"movies": [i for i in picks["m"] if i not in dropped["m"]],
                      "series": [i for i in picks["s"] if i not in dropped["s"]]}
        provider["vod"] = vod
        result[provider["id"]] = (added, removed)
    return result


def set_add_all(cfg, pid, kind, group, on, titles, dest="channels"):
    """Switch a group's Add all on or off for `dest` (in place). On: the group's hand-picks for that destination
    become the group's own (they leave the picks; the group carries them now). Off: the whole group leaves that
    destination, including titles that were hand-picked before Add all was switched on (any pick left in the group
    goes too). The other destinations' choices are untouched. `titles`: the provider's catalog (Catalogs.get), read
    before the config is locked."""
    all_field, picks_field = _FIELDS[dest]
    for provider in cfg.get("providers") or []:
        if provider.get("id") != pid:
            continue
        vod = vodlib.materialize(provider.get("vod"))
        name = "movies" if kind == "m" else "series"
        if group not in (vod.get(name) or []):
            raise ValueError("that group is not available; make it available on the Providers page first")
        groups = [g for g in vod[all_field].get(name) or [] if g != group]
        if on:
            groups.append(group)
        inside = {t.id for t in titles if t.kind == kind and group in t.groups}
        vod[picks_field][name] = [i for i in vod[picks_field].get(name) or [] if str(i) not in inside]
        vod[all_field][name] = groups
        provider["vod"] = vod
        return
    raise KeyError(pid)


def apply_availability(vod, groups, by_key):
    """The provider's vod with these groups available (in place on a materialized copy): Add all and hand-picks of
    groups made unavailable go, for every destination alike; a pick whose title is not in the list now (the
    provider left it out for a while) is kept."""
    vod.update(groups)

    def kept(kind, ids):
        avail = set(groups["movies" if kind == "m" else "series"])
        return [i for i in ids if by_key.get("%s:%s" % (kind, i)) is None
                or avail.intersection(by_key["%s:%s" % (kind, i)].groups)]
    for all_field, picks_field in _FIELDS.values():
        vod[all_field] = {k: [g for g in vod[all_field].get(k) or [] if g in groups[k]] for k in ("movies", "series")}
        vod[picks_field] = {"movies": kept("m", vod[picks_field].get("movies") or []),
                            "series": kept("s", vod[picks_field].get("series") or [])}
    return vod


class Episodes:
    def forget(self, pid):
        with self._lock:
            self._by_pid.pop(str(pid), None)
            self._by_pid.pop(pid, None)
    """How many episodes each series has, as the library files them (positive numbers, one per season and episode),
    from the episode cache (Xtream) or the provider's catalog (M3U); read again when the file changes."""

    def __init__(self):
        self._lock = threading.Lock()
        self._by_pid = {}

    def counts(self, pid, m3u=False):
        from app.providers import vod as vodcat
        path = vodcat.cache_path(pid) if m3u else vodcat.cache_path(pid, "-episodes")
        try:
            st = os.stat(path)
            stamp = (path, st.st_mtime, st.st_size)
        except OSError:
            return {}
        with self._lock:
            hit = self._by_pid.get(pid)
            if hit and hit[0] == stamp:
                return hit[1]
        try:
            with open(path, encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return {}
        if m3u:
            data = (data or {}).get("episodes") or {}
        out = {}
        for sid, entry in (data or {}).items():
            eps = entry.get("episodes") if isinstance(entry, dict) else entry
            if isinstance(eps, list):
                seen = set()
                for ep in eps:
                    if isinstance(ep.get("season") if isinstance(ep, dict) else None, bool) \
                            or isinstance(ep.get("episode") if isinstance(ep, dict) else None, bool):
                        continue
                    try:
                        key = (int(ep.get("season") or 0), int(ep.get("episode") or 0))
                    except (TypeError, ValueError, AttributeError, OverflowError):
                        try:
                            key = (int(float(ep.get("season"))), int(float(ep.get("episode"))))
                        except (TypeError, ValueError, AttributeError, OverflowError):
                            continue
                    if key[1] > 0 and abs(key[0]) <= 10 ** 6 and abs(key[1]) <= 10 ** 6:
                        seen.add(key)
                out[str(sid)] = len(seen)
        with self._lock:
            self._by_pid[pid] = (stamp, out)
        return out


def chosen(titles, choices):
    """What goes to Channels DVR under these choices, per title: {(kind, title): {"all": the Add all copy or None,
    "picks": {id: Title}}}. Add all copies of one title are one item (as the plan files them); each hand-pick beside
    them is one more."""
    out = {}
    for t in titles:
        via = choices.via(t)
        if not via:
            continue
        copies = out.setdefault((t.kind, t.dup), {"all": None, "picks": {}})
        if via == "all":
            copies["all"] = copies["all"] or t
        else:
            copies["picks"][t.id] = t
    return out


def difference(titles, before, after, episodes):
    """Items (and episodes, where known) that leave and that join Channels DVR between two sets of choices, copy by
    copy. A hand-pick that becomes its title's only Add all copy (or the reverse) neither leaves nor joins; a pick
    folded into an Add all copy that was already there leaves."""
    old, new = chosen(titles, before), chosen(titles, after)
    empty = {"all": None, "picks": {}}

    def moving(src, other):
        out = []
        for key, mine in src.items():
            them = other.get(key, empty)
            for ident, t in mine["picks"].items():
                if ident in them["picks"]:
                    continue
                if them["all"] is not None and them["all"].id == ident and mine["all"] is None:
                    continue   # the pick became the title's Add all copy: the same item
                out.append(t)
            if mine["all"] is not None and them["all"] is None and mine["all"].id not in them["picks"]:
                out.append(mine["all"])
        return out

    def tally(items):
        movies = sum(1 for t in items if t.kind == "m")
        shows = [t for t in items if t.kind == "s"]
        known = [episodes[t.id] for t in shows if t.id in episodes]
        return {"titles": len(items), "movies": movies, "shows": len(shows), "episodes": sum(known),
                "shows_unread": len(shows) - len(known)}
    return {"leaving": tally(moving(old, new)), "joining": tally(moving(new, old))}


def now_iso():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
