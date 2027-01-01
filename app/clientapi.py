"""Client API (/client/v1): what coax's own apps and the Kodi add-on ask, behind the thin handlers in app/server.py.

docs/client-api/openapi.yaml is the contract and tests/fixtures/clientapi holds its recorded answers; both change with
a route here.
"""
import base64
import hmac
import json
import logging
import os
import re
import secrets
import threading
import time
import uuid

from app import VERSION
from app import mdns
from app import adbreaks, captionlog, playing, pvr
from app.config import atomic_write, remote_origin
from app.recordings import hls

log = logging.getLogger("coax.clientapi")

API = 1
MEDIA_FOR = 6 * 3600   # a media token's life
RECORDING = "recording"   # the kind of a recording's media token
MEDIA_GAP = 120        # one in use when it ends goes on until it is unused this long: a player keeps its address
NOTES_EVERY = 30       # seconds between an app's asks for notifications
NOTE_TITLES = {"blocked": "Stream blocked", "promoted": "New main stream", "reordered": "Streams reordered",
               "overflow": "Over the game channel limit", "message": "Message",
               "recording_stopped": "Recording incomplete", "recording_done": "Recording finished"}
STREAM_NOTES = ("blocked", "promoted", "reordered")   # their title names the channel


def identity(data_dir):
    """This server's {"id", "key"} from server.json (0600, never in a backup), made at the first start. Apps know a
    server by its id. The key never leaves coax."""
    path = os.path.join(data_dir, "server.json")
    made = {"id": str(uuid.uuid4()), "key": base64.b64encode(secrets.token_bytes(32)).decode("ascii")}
    try:
        with open(path, encoding="utf-8") as handle:
            found = json.load(handle)
        if found["id"] and isinstance(found["id"], str) and len(base64.b64decode(found["key"])) == 32:
            return found
        raise ValueError("incomplete")
    except FileNotFoundError:
        pass
    except OSError as exc:   # it may be fine: never replace it, every app would see another server
        log.error("cannot read server.json, using a new server id until the next start: %s", exc)
        return made
    except (ValueError, TypeError, KeyError):
        log.warning("server.json is damaged: made a new server id")
    try:
        atomic_write(path, json.dumps(made, indent=1).encode("utf-8"))
    except OSError as exc:
        log.error("cannot save server.json, the server id changes at the next start: %s", exc)
    return made


def _signature(key, kind, text):
    """Each kind but a channel's has a key of its own: a channel's uuid can be any text, so also what another kind names."""
    key = base64.b64decode(key)
    return hmac.digest(hmac.digest(key, b"coax " + kind.encode(), "sha256") if kind else key, text, "sha256")


def mint(key, device_id, channel, life=MEDIA_FOR, kind=""):
    """The t= of one channel's playlist and segment addresses, for a player that cannot send the device's token.
    key is identity()'s, channel the uuid in the address. With kind RECORDING, channel is a recording's id."""
    text = b"%s|%s|%d" % (device_id.encode(), channel.encode(), time.time() + life)
    mac = _signature(key, kind, text)
    return base64.urlsafe_b64encode(text + b"|" + mac).decode("ascii").rstrip("=")


def media_device(key, token, channel, kind=""):
    """(the id of the device a t= was made for, when it ends), or None: not one of coax's, or another channel's or kind's."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", token):   # b64decode skips what is not base64, and playlists repeat it
        return None
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except ValueError:
        return None
    text, mac = raw[:-33], raw[-33:]
    if not hmac.compare_digest(mac, b"|" + _signature(key, kind, text)):
        return None
    device_id, uid, expiry = text.decode().split("|")
    return (device_id, int(expiry)) if uid == channel else None


class MediaUses:
    """When each t= was last used, in memory only: after a restart one that has ended stays ended."""

    def __init__(self):
        self.lock = threading.Lock()
        self.seen = {}

    def allow(self, token, expiry):
        """True while the t= has not ended, or was in use until now. Only for one that is otherwise good: this is a use."""
        with self.lock:
            now = time.time()
            self.seen = {t: at for t, at in self.seen.items() if now - at < MEDIA_GAP}
            if now >= expiry and token not in self.seen:
                return False
            self.seen[token] = now
            return True


def server_info(server_id, cfg, accounts, tunnel):
    """What anyone may know before signing in. tunnel is app.tunnel.Tunnel, or None."""
    access = cfg.get("access") or {}
    public = remote_origin(access.get("remote_url")) if accounts and access.get("remote_discovery") else ""
    state = tunnel.status() if tunnel and not public else {}
    return {"id": server_id, "name": mdns.shown(), "version": VERSION, "api": API, "accounts": accounts,
            "signin_at_home": bool(access.get("require_signin_at_home")), "link": True,
            "remote_url": public or (state["url"] if state.get("state") == "connected" else "")}


def playable(rec, store):
    """{key system: whether something is saved that it can play}."""
    # Video has to be saved: sound alone plays nothing, and the master would list empty quality levels.
    saved = any(track["kind"] == "video" and store.has_rows(rec["id"], track["id"]) for track in rec["tracks"])
    return {system: saved and system in rec["systems"] for system in (hls.FAIRPLAY, hls.WIDEVINE)}


def recording(rec, store, user, owner=None):
    """One recording as user sees it, with the owner's name when one is given. store is app.recordings.store.Store; it can
    raise OSError."""
    refused, program = rec["refused"], rec.get("program")
    if rec["state"] == "recording":
        duration = max(0.0, time.time() - rec["start"])
    else:
        duration = rec.get("duration")
        if duration is None:   # ended before the length was stored
            duration = rec["end"] - rec["start"]
    out = {"id": rec["id"], "channel": rec["channel"], "start": int(rec["start"]), "end": int(rec["end"]),
           "state": rec["state"], "reason": rec["reason"], "systems": rec["systems"],
           "playable": playable(rec, store),
           # One refusal can be a hiccup of the source.
           "unlicensed_since": int(refused[0]["time"]) if len(refused) > 1 else None, "position": store.position(rec["id"], user),
           "mine": rec.get("owner") == user,
           "title": (program or {}).get("title") or rec["channel"]["name"], "program": program,
           "duration": float(duration), "rotating": rec.get("rotating", False), "timer": None}
    if owner is not None:
        out["owner"] = owner
    return out


def notification(note, undo, watch):
    """One of FeedHealth's notes as an app gets it. undo: the caller may undo. watch: the name of the channel to offer,
    or None."""
    kind = note.get("kind")
    title = NOTE_TITLES.get(kind, "Notification")
    if kind in STREAM_NOTES and note.get("channel"):
        title += ": " + note["channel"]
    actions = []
    if undo and note.get("undo") and not note.get("undone"):
        actions.append({"type": "undo", "label": "Undo"})
    if watch:
        actions.append({"type": "channel", "label": "Watch " + watch, "uid": note["uid"]})
    return {"id": note["id"], "t": int(note["t"]), "kind": kind, "title": title, "text": note.get("text") or "",
            "popup": bool(note.get("popup")), "read": note["read"], "undone": bool(note.get("undone")),
            "actions": actions}


def capabilities(cfg, catalogs, place, recordings):
    """place: "home" or "away", where the caller is now. recordings: whether coax can save any."""
    limits = cfg.get("quality") or {}
    return dict(pvr.capabilities(cfg, catalogs=catalogs), recordings=recordings, roles=True, profiles=True, link=True, report=True,
                playing=playing.EVERY, favorites=True, notifications=NOTES_EVERY,
                ads=adbreaks.EVERY,
                hls_everywhere=False, abr=False,
                quality={"now": place, "home": limits.get("home"), "away": limits.get("away")},
                **({"captions": captionlog.EVERY} if cfg["access"]["collect_captions"] else {}))
