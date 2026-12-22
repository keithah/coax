"""The audit log: who signed in, who changed what and who started a Watch play, and from where.

One JSON object per line in /data/audit.jsonl, rotated to audit.jsonl.1 past AUDIT_MAX (one old file kept). It
never holds a request body, query string, cookie or header value. Not in backups.
"""
import datetime
import json
import logging
import os
import threading

log = logging.getLogger("coax.audit")

AUDIT_MAX = 5 * 1024 * 1024
_lock = threading.Lock()


def _path(data_dir):
    return os.path.join(data_dir, "audit.jsonl")


def record(data_dir, event, user, ip, via, **fields):
    entry = {"at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
             "event": event, "user": user, "ip": ip, "via": via}
    if "path" in fields:
        fields["path"] = str(fields["path"]).split("?")[0]
    if "name" in fields:
        fields["name"] = str(fields["name"])[:64]
    entry.update(fields)
    # ascii: a lone surrogate in a device's name cannot be written as UTF-8, and its record would be lost
    line = json.dumps(entry, ensure_ascii=True) + "\n"
    path = _path(data_dir)
    try:
        with _lock:
            try:
                if os.path.getsize(path) > AUDIT_MAX:
                    os.replace(path, path + ".1")
            except OSError:
                pass
            fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as handle:
                handle.write(line)
    except (OSError, ValueError) as exc:
        log.warning("audit log not written: %s", exc)


def _lines(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.readlines()
    except OSError:
        return []


def read(data_dir, limit=500):
    path = _path(data_dir)
    with _lock:
        lines = _lines(path)
        if len(lines) < limit:
            lines = _lines(path + ".1") + lines
    rows = []
    for line in reversed(lines):
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
        if len(rows) >= limit:
            break
    return rows
