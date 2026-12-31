"""Backups: daily snapshots of coax's data, manual backups, and restore.

A backup is one .tar.gz in /data/backups (mode 0600, it holds provider passwords) with:
  config.json            settings, providers, channels, lineups
  users.json             accounts, profiles and grants (scrypt hashes). Never sessions.json or devices.json
  feedhealth.json        Smart Standby history and blocks (cache/feedhealth.json)
  notifications.json     the bell
  history/*.jsonl        each channel's 10-minute stream history (cache/history)
  plex-viewstate.json    Plex resume points and watched marks (cache/plex-viewstate.json)
  plex-client-id         the id plex.tv knows coax by (cache/plex-client-id)
  dvr_collections.json   the Channel collection entries coax added (without it, a restore would leave coax's old
                         entries in Channels DVR for good, unknown as coax's)
  dvr-history.jsonl      a year of what Channels DVR played (the DVR page); it cannot be read back from the DVR
Caches coax rebuilds on its own (catalogs, guides, Gracenote index, Plex details and pictures) are left out, and so
is what coax keeps about the titles it put into Channels DVR, Jellyfin and Emby: that follows what those servers
hold now, and an older copy would make coax add titles again that are already there.
dvr_guide.json (Channels DVR guide refreshes owed after a renumber, the numbers channels left, parts whose
write a source clash refused, and those parts' last applied numbers — refused parts are re-judged against the
restored config, held numbers only decide the retry's guide refresh) is left out too:
a restore is a config change, which the DVR sync compares with the numbers it last synced, so a restore that moves
numbers asks for the refresh by itself (unless coax restarts before that sync runs).

A restore takes the backup's users.json only on a server with no account that can sign in now (none added, or all
deleted: the default user alone, or no file), which is what rebuilding a server needs. A server with at least one
account keeps its own, so there a restore never brings back a deleted user or undoes a block. Undoing a restore that
brought accounts in with the pre-restore backup therefore does not remove them.

Restoring first saves the current state as a "pre-restore" backup, so a restore can always be undone.
Older backups that are a plain config.json are still listed and restore the config only.
"""

import contextlib
import io
import json
import logging
import os
import re
import tarfile
import threading
import time

from app import auth
from app import config as configmod

log = logging.getLogger("coax.backups")
NAME = re.compile(r"^config-\d{8}-\d{6}(?:-\d+)?-(auto|manual|pre-restore)\.(json|tar\.gz)$")
_lock = threading.Lock()
_STOP = threading.Event()


def stop():
    """Ask the daily-backup loop to end (shutdown): it checks between checks."""
    _STOP.set()
CACHE_FILES = ("plex-viewstate.json", "plex-client-id")   # kept as they are in data/cache


def folder(store):
    return os.path.join(store.data_dir, "backups")


def settings(cfg):
    b = cfg.get("backups") or {}
    return {"enabled": b.get("enabled", True) is not False, "time": b.get("time") or "03:30",
            "keep": int(b.get("keep") or 14)}


# data files beside config.json that a backup carries and a restore puts back
DATA_FILES = ("notifications.json", "dvr_collections.json", "dvr-history.jsonl",
              "sports-channels.json", "sports-record.json", "sports-seeded.json")


def _extras(store):
    """(name in the archive, path on disk) for the data files that go with the config."""
    d = store.data_dir
    out = [("users.json", os.path.join(d, "users.json")),
           ("feedhealth.json", os.path.join(d, "cache", "feedhealth.json")),
           ("notifications.json", os.path.join(d, "notifications.json")),
           ("dvr_collections.json", os.path.join(d, "dvr_collections.json")),
           ("dvr-history.jsonl", os.path.join(d, "dvr-history.jsonl")),
           # the sports state the config's follows and Record entries lean on: without it a restore follows
           # teams the user unfollowed again, renumbers the game channels and strands Record's guide entries
           ("sports-channels.json", os.path.join(d, "sports-channels.json")),
           ("sports-record.json", os.path.join(d, "sports-record.json")),
           ("sports-seeded.json", os.path.join(d, "sports-seeded.json"))]
    out += [(name, os.path.join(d, "cache", name)) for name in CACHE_FILES]
    hist = os.path.join(d, "cache", "history")
    try:
        for n in sorted(os.listdir(hist)):
            if n.endswith(".jsonl"):
                out.append(("history/" + n, os.path.join(hist, n)))
    except OSError:
        pass
    return [(a, p) for a, p in out if os.path.isfile(p)]


def _config_of(path):
    if path.endswith(".json"):
        with open(path, "rb") as handle:
            return json.loads(handle.read().decode("utf-8-sig"))
    with tarfile.open(path, "r:gz") as tar:
        return json.loads(tar.extractfile("config.json").read().decode("utf-8-sig"))


def _info(path):
    name = os.path.basename(path)
    kind = NAME.match(name).group(1)
    channels = providers = None
    try:
        data = _config_of(path)
        channels, providers = len(data.get("channels") or []), len(data.get("providers") or [])
    except (OSError, ValueError, KeyError, tarfile.TarError, AttributeError):
        pass
    st = os.stat(path)
    return {"name": name, "kind": kind, "size": st.st_size, "channels": channels, "providers": providers,
            "full": name.endswith(".tar.gz"),
            "created": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))}


def list_backups(store):
    d = folder(store)
    try:
        names = [n for n in os.listdir(d) if NAME.match(n)]
    except FileNotFoundError:
        return []
    paths = sorted((os.path.join(d, n) for n in names), key=os.path.getmtime, reverse=True)
    return [_info(p) for p in paths]


def _add(tar, arcname, data):
    ti = tarfile.TarInfo(arcname)
    ti.size = len(data)
    ti.mtime = int(time.time())
    ti.mode = 0o600
    tar.addfile(ti, io.BytesIO(data))


def create(store, kind="manual"):
    with _lock:
        d = folder(store)
        os.makedirs(d, exist_ok=True)
        base = time.strftime("config-%Y%m%d-%H%M%S")
        name, n = "%s-%s.tar.gz" % (base, kind), 1
        while os.path.exists(os.path.join(d, name)):
            n += 1
            name = "%s-%d-%s.tar.gz" % (base, n, kind)
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            _add(tar, "config.json", json.dumps(store.snapshot(), indent=2).encode("utf-8"))
            for arc, path in _extras(store):
                try:
                    with open(path, "rb") as handle:
                        _add(tar, arc, handle.read())
                except OSError:
                    pass
        configmod.atomic_write(os.path.join(d, name), buf.getvalue())
    log.info("backup saved: %s", name)
    return _info(os.path.join(d, name))


def _path(store, name):
    if not NAME.match(name or ""):
        raise ValueError("not a coax backup name: %s" % name)
    path = os.path.join(folder(store), name)
    if not os.path.isfile(path):
        raise FileNotFoundError(name)
    return path


def read(store, name):
    with open(_path(store, name), "rb") as handle:
        return handle.read()


def delete(store, name):
    os.remove(_path(store, name))
    log.info("backup deleted: %s", name)


def _write_file(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    configmod.atomic_write(path, data)   # 0600 + fsync, like every other sensitive write


# every file auth.migrate() can write
_USER_FILES = ("users.json", "devices.json", "sessions.json", "users.json.bak", "devices.json.bak",
               "sessions.json.bak", "users-migrating.json")


@contextlib.contextmanager
def _all_or_nothing(paths):
    """Puts the files back as they were (or removes new ones) when the block raises."""
    before = {}
    for path in paths:
        try:
            with open(path, "rb") as handle:
                before[path] = handle.read()
        except FileNotFoundError:
            before[path] = None
    try:
        yield
    except BaseException:
        for path, data in before.items():
            try:
                if data is not None:
                    _write_file(path, data)
                elif os.path.exists(path):
                    os.remove(path)
            except OSError:   # the others still go back
                log.exception("could not put %s back", os.path.basename(path))
        raise


def _default_user(users):
    """(id, main profile id) of the default user, None without one."""
    user = next((u for u in users._all() if u.get("default")), None)
    return user and (user.get("id"), next((p["id"] for p in user.get("profiles") or [] if p.get("owner")), None))


def _restore_users(store, users, sessions, devices, blob):
    """Writes the backup's users.json, migrated, unless the server has accounts of its own. True when written."""
    with users.lock:   # an account added meanwhile must not be overwritten
        if not users.none_made():   # not empty(): that is True for a file that cannot be read too
            log.info("restore: the accounts stay as they are")
            return False
        data = json.loads(blob.decode("utf-8-sig"))
        if not isinstance(data, list) or not all(
                isinstance(u, dict) and isinstance(u.get("name"), str) and u["name"]
                and (u.get("hash") or u.get("default")) for u in data):
            raise ValueError("the backup's users.json is not a list of accounts")
        old = _default_user(users)
        with sessions.lock, devices.lock:   # no request saves over what the migration writes
            held = dict(devices.items)   # before it: the migration drops what is on a user it does not know
            try:
                with _all_or_nothing([os.path.join(store.data_dir, n) for n in _USER_FILES]):
                    _write_file(users.path, blob)
                    auth.migrate(store.data_dir, store.get()["access"]["home_device_admin"], defer=True)
                    new = _default_user(users)
                    if old and new and old != new:
                        auth.reown_later(store.data_dir, {old[0]: new[0]})
                        devices.load()
                        # Home devices follow the default user, from its main profile to the new one. One on another of
                        # its profiles stays behind and is signed out: the main one could give it more.
                        for token, item in held.items():
                            if item["user"] == old[0] and item.get("profile") in (None, old[1]):
                                devices.items[token] = dict(item, user=new[0], profile=new[1], pin=None, top=None,
                                                            linked_by=new[0] if item.get("linked_by") == old[0]
                                                            else item.get("linked_by"))
                        auth._save(devices.path, devices.items)
            finally:
                sessions.load()
                devices.load()
    return True


def restore(store, name, on_data_restored=None, writers=None, lock=None, users=None, sessions=None, devices=None):
    """Replace the live data with a backup. The current state is backed up first. `writers` maps a file in the
    backup to a function that takes it over instead of a plain write (the Plex watch state, kept in memory too).
    `users`, `sessions` and `devices` are the running server's (app.auth), for their locks and what they hold."""
    path = _path(store, name)
    data = _config_of(path)
    if not isinstance(data, dict):
        raise ValueError("%s is not a coax config" % name)
    extras = {}
    if path.endswith(".tar.gz"):
        with tarfile.open(path, "r:gz") as tar:
            for m in tar.getmembers():
                arc = m.name
                if not m.isfile():
                    continue
                if arc in ("users.json", "feedhealth.json",) + DATA_FILES + CACHE_FILES or \
                        re.match(r"^history/[0-9A-Za-z_-]+\.jsonl$", arc):
                    extras[arc] = tar.extractfile(m).read()
    safety = create(store, "pre-restore")
    store.replace(data)
    d = store.data_dir
    written, errors = [], {}
    blob = extras.pop("users.json", None)
    if blob is not None:
        try:
            if _restore_users(store, users or auth.Users(d), sessions or auth.Sessions(d), devices or auth.Devices(d),
                              blob):
                written.append("users.json")
        except Exception as exc:  # noqa: BLE001 - reported like the other files
            log.warning("could not restore users.json: %s", exc)
            errors["users.json"] = str(exc)
    # `lock` (Smart Standby's, when the caller passes it) is held across the extras write and
    # the reload callback: a problem() landing in between would otherwise overwrite the
    # restored feedhealth file with stale in-memory state, or be overwritten by the swap.
    with lock if lock is not None else contextlib.nullcontext():
        for arc, blob in extras.items():
            if arc == "feedhealth.json":
                target = os.path.join(d, "cache", "feedhealth.json")
            elif arc in DATA_FILES:
                target = os.path.join(d, arc)
            else:
                target = os.path.join(d, "cache", arc)
            try:
                if writers and arc in writers:
                    writers[arc](blob)
                else:
                    _write_file(target, blob)
                written.append(arc)
            except Exception as exc:  # noqa: BLE001 - reported per file below; the restore continues
                log.warning("could not restore %s: %s", arc, exc)
                errors[arc] = str(exc)
        if extras and on_data_restored is not None:
            try:
                on_data_restored()
            except Exception:  # noqa: BLE001
                log.exception("reloading restored data failed")
    log.warning("restored from %s (previous state saved as %s)", name, safety["name"])
    result = {"restored": name, "pre_restore": safety["name"], "files": sorted(["config.json"] + written)}
    if errors:
        result["errors"] = errors
        log.warning("restore of %s incomplete: %s", name, ", ".join(sorted(errors)))
    return result


def prune(store, keep):
    autos = [b for b in list_backups(store) if b["kind"] == "auto"]
    for old in autos[keep:]:
        try:
            os.remove(os.path.join(folder(store), old["name"]))
            log.info("old automatic backup removed: %s", old["name"])
        except OSError:
            pass


def _done_today(store):
    # By file name only: list_backups() opens every archive, too costly for a check every 30 s.
    today = time.strftime("config-%Y%m%d-")
    try:
        names = os.listdir(folder(store))
    except OSError:
        return False
    return any(n.startswith(today) and (m := NAME.match(n)) and m.group(1) == "auto" for n in names)


def start(store, interval=30):
    """Daily backup at the configured time (container local time). Runs once per day; if coax was
    down at that time, it runs on the next check after it. Never raises."""
    def loop():
        while not _STOP.is_set():
            try:
                s = settings(store.get())
                if s["enabled"] and time.strftime("%H:%M") >= s["time"] and not _done_today(store):
                    create(store, "auto")
                    prune(store, s["keep"])
            except Exception:  # noqa: BLE001 - backups never take coax down
                log.exception("scheduled backup failed")
            _STOP.wait(interval)
    threading.Thread(target=loop, name="coax-backups", daemon=True).start()
    log.info("backups: daily, kept in %s", folder(store))
