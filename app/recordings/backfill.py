"""Opt in with python3 -m app.recordings.backfill RECORDINGS_FOLDER RECORDING_ID.
Only finished recordings. Keeps recovered events separately, never replaces a file."""
import argparse
import ctypes
import errno
import json
import os
import tempfile

from app.config import _fsync_dir
from app.recordings import emsg
from app.recordings.store import Store


def recover(store, rec_id):
    """Count segments covered only after applying the recovered events."""
    rec = store.get(rec_id)
    if not rec or rec["id"] != rec_id or rec["state"] not in ("done", "stopped"):
        raise ValueError("expected a finished recording")
    recovered, marked = {}, 0
    for track in rec["tracks"]:
        if track["kind"] != "video":
            continue
        rows = store.rows(rec_id, track["id"])
        existing = emsg.ranges(rows)
        for row in rows:
            if "zero" in row and "emsg" not in row:
                path = store.path(rec_id, row["file"])
                if not path or not os.path.isfile(path):
                    raise ValueError("missing segment")
                with open(path, "rb") as handle:
                    row["emsg"] = emsg.events(handle, row)
                if row["emsg"]:
                    recovered[row["file"]] = row["emsg"]
        marked += len(emsg.ranges(rows).keys() - existing.keys())
    if recovered:
        folder = os.path.join(store.root, rec_id)
        path = os.path.join(folder, "emsg.json")
        data = json.dumps({"events": recovered}, allow_nan=False).encode()
        try:
            _publish(path, data)
        except FileExistsError:
            with open(path, "rb") as existing:
                if json.load(existing) != json.loads(data):
                    raise
    return marked


def _rename_exclusive(source, path):
    """Never emulate an exclusive rename with an existence check and a replace."""
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(source), os.fsencode(path)
    if hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, src, -100, dst, 1)  # Linux AT_FDCWD, RENAME_NOREPLACE
    elif hasattr(libc, "renamex_np"):
        result = libc.renamex_np(src, dst, 4)  # Darwin RENAME_EXCL
    else:
        raise OSError(errno.ENOSYS, "exclusive rename unavailable")
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def _publish(path, data):
    """Publish a complete private file or leave the destination untouched."""
    folder = os.path.dirname(path)
    handle = tempfile.NamedTemporaryFile(dir=folder, delete=False)
    try:
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        try:
            os.link(handle.name, path)
        except OSError as error:
            if error.errno not in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS):
                raise
            _rename_exclusive(handle.name, path)
            handle = None
    finally:
        if handle is not None:
            os.unlink(handle.name)
    _fsync_dir(folder)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root")
    parser.add_argument("id")
    args = parser.parse_args()
    try:
        print("Additional video segments covered by recovered events:", recover(Store(args.root), args.id))
    except (KeyError, ValueError, OSError, TypeError) as error:
        parser.exit(1, "Could not recover markers (%s)\n" % type(error).__name__)
