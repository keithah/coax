"""Client API (/client/v1): what coax's own apps ask, behind the thin handlers in app/server.py.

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
import time
import uuid

from app import VERSION
from app import mdns
from app import pvr
from app.config import atomic_write

log = logging.getLogger("coax.clientapi")

API = 1
MEDIA_FOR = 6 * 3600   # a media token's life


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


def mint(key, device_id, channel):
    """The t= of one channel's playlist and segment addresses, for a player that cannot send the device's token.
    key is identity()'s, channel the uuid in the address."""
    text = b"%s|%s|%d" % (device_id.encode(), channel.encode(), time.time() + MEDIA_FOR)
    mac = hmac.digest(base64.b64decode(key), text, "sha256")
    return base64.urlsafe_b64encode(text + b"|" + mac).decode("ascii").rstrip("=")


def media_device(key, token, channel):
    """The id of the device a t= was made for, or None: not one of coax's, expired, or another channel's."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", token):   # b64decode skips what is not base64, and playlists repeat it
        return None
    try:
        raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
    except ValueError:
        return None
    text, mac = raw[:-33], raw[-33:]
    if not hmac.compare_digest(mac, b"|" + hmac.digest(base64.b64decode(key), text, "sha256")):
        return None
    device_id, uid, expiry = text.decode().split("|")
    return device_id if uid == channel and time.time() < int(expiry) else None


def server_info(server_id, cfg, accounts, tunnel):
    """What anyone may know before signing in. tunnel is app.tunnel.Tunnel, or None."""
    state = tunnel.status() if tunnel else {}
    return {"id": server_id, "name": mdns._instance(), "version": VERSION, "api": API, "accounts": accounts,
            "signin_at_home": bool((cfg.get("access") or {}).get("require_signin_at_home")), "link": True,
            "remote_url": state["url"] if state.get("state") == "connected" else ""}


def pvr_config(cfg):
    """cfg for app.pvr with the Kodi output on: its switch in Settings is for Kodi, never for coax's own apps."""
    return dict(cfg, kodi=dict(cfg.get("kodi") or {}, enabled=True))


def channels(rows):
    """app.pvr's channel records for an app: "streams" alone, since "stream" names the source's own addresses."""
    return [dict({k: v for k, v in row.items() if k not in ("stream", "stream_url")}, playable=bool(row["streams"]))
            for row in rows]


def capabilities(cfg, catalogs):
    return dict(pvr.capabilities(pvr_config(cfg), catalogs=catalogs), roles=True, profiles=True, link=True,
                hls_everywhere=False, abr=False)
