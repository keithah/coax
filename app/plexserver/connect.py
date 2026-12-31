"""Connect to Plex: one button in Settings instead of claiming the sidecar and making its libraries by hand.

The flow is plex.tv's PIN sign-in, the one Plex's own apps use:
1. coax asks plex.tv for a PIN (POST /api/v2/pins) under its own client identifier (a random id kept in
   <data>/cache/plex-client-id, so plex.tv lists one "coax" device however often Connect is pressed) and hands the
   browser app.plex.tv's sign-in page for it.
2. The page polls; once the user signs in, the PIN carries the user's token.
3. With that token coax claims the identity sidecar if it is not claimed yet (a claim code from plex.tv, posted to
   the sidecar's /myplex/claim), names it "Coax", and creates the two control libraries it is missing ("Coax Movies"
   and "Coax TV Shows"). Whoever the sidecar shares those with may use coax's libraries (auth.py).
4. coax tells the sidecar where the Plex apps reach Coax (customConnections = http://<host of Base URL>:<plex.port>),
   on Connect and again whenever Base URL or the Plex port changes, so ADVERTISE_IP is only an optional override.

Disconnect undoes it: the sidecar's own device entry is deleted from the plex.tv account (found in devices.xml by its
ProcessedMachineIdentifier, deleted with its own PlexOnlineToken), coax remembers that machine as disconnected
(<data>/cache/plex-disconnected) and stops serving it; the next Connect claims it again. A Disconnect while coax
serves no Plex server cannot reach plex.tv for it: the machine is only put aside, the marker says "listed", and a
later Disconnect with the server still deletes the device.

The user's token is used for these calls only and never logged or returned; this class does not keep it (the one
sign-in, app.guide.plexaccount, keeps it for the guide). Error messages name what
failed, never an address that could carry a code.
"""

import logging
import os
import threading
import re
import time
import urllib.parse
import ipaddress
import uuid
import xml.etree.ElementTree as ET

import requests

from app.plexserver import tls as tlsmod

log = logging.getLogger("coax.plex")

PLEX_TV = "https://plex.tv"
AUTH_PAGE = "https://app.plex.tv/auth#?"
PRODUCT = "coax"
TIMEOUT = 15
DEFAULT_PORT = 32499
PIN_LIFETIME = 30 * 60        # plex.tv's PINs live about this long; older ones are forgotten
_SURROGATES = re.compile("[\ud800-\udfff]")   # a surrogate base_url host must not crash requests' URL prepare
CLAIM_WAIT = 15.0             # seconds the sidecar gets to report itself claimed
CONTROL_LIBRARIES = (
    # (title, type, agent, scanner, folder inside the sidecar)
    ("Coax Movies", "movie", "tv.plex.agents.movie", "Plex Movie", "/control-media/movies"),
    ("Coax TV Shows", "show", "tv.plex.agents.series", "Plex TV Series", "/control-media/tv"),
)
NOT_AUTHORIZED_HINT = ("the Plex sidecar refused coax (\"Not authorized\"): start it with "
                       "ALLOWED_NETWORKS=10.0.0.0/8,172.16.0.0/12,192.168.0.0/16 so coax may reach it before it "
                       "is claimed. If it refuses with them set (newer Plex versions do), claim it at its start: "
                       "put a code from plex.tv/claim in PLEX_CLAIM, run docker compose up -d within 4 minutes, "
                       "empty PLEX_CLAIM again, then press Connect once more")


class ConnectError(Exception):
    pass


class Refused(ConnectError):
    """The token was not accepted (401 or 403)."""


class NoSidecar(ConnectError):
    """There is no sidecar to work on: no identity server URL, or no identity in its folder."""


def advertised(cfg):
    """Where the Plex apps reach Coax: {"host", "port", "url", "warning"} from Settings > Base URL's host and the Plex
    port. `url` is empty when Base URL is; `warning` says why the apps may not get through."""
    port = DEFAULT_PORT
    try:
        port = int(((cfg or {}).get("plex") or {}).get("port") or DEFAULT_PORT)
    except (TypeError, ValueError):
        pass
    base = _SURROGATES.sub("", (((cfg or {}).get("server") or {}).get("base_url") or "").strip())
    try:
        host = (urllib.parse.urlsplit(base).hostname or "") if base else ""
    except ValueError:
        host = ""
    if not host:
        return {"host": "", "port": port, "url": "",
                "warning": "Set Settings > Base URL so coax can tell the Plex apps where Coax is."}
    shown = "[%s]" % host if ":" in host else host
    out = {"host": host, "port": port, "url": "http://%s:%d" % (shown, port), "warning": ""}
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host.lower() == "localhost" or host.lower().endswith(".localhost")
    if loopback:
        out["warning"] = ("Base URL is %s, which only this machine reaches: set it to this machine's LAN address so "
                          "the Plex apps can reach Coax." % host)
    return out


def _marker(data_dir):
    return os.path.join(data_dir, "cache", "plex-disconnected")


def _marked(data_dir):
    """The marker's lines: the machine identifier, then "listed" when its device is still in the Plex account."""
    try:
        with open(_marker(data_dir)) as handle:
            return handle.read().split()
    except OSError:
        return []


def disconnected_machine(data_dir):
    """The machine identifier Disconnect put aside ("" when none): removed from plex.tv, or, when Disconnect ran
    with the Plex server off, only no longer used (still_listed)."""
    return (_marked(data_dir) or [""])[0]


def is_disconnected(data_dir, machine_id):
    """Whether Disconnect put this machine aside and no Connect has claimed it since."""
    return bool(machine_id) and disconnected_machine(data_dir) == machine_id


def still_listed(data_dir):
    """Whether the machine put aside is still a device in the Plex account (Disconnect could not reach plex.tv
    for it), so a later Disconnect has that left to do."""
    return _marked(data_dir)[1:] == ["listed"]


def claimed_identity(settings, data_dir):
    """The sidecar's identity (app.plexserver.tls) while it is claimed and Disconnect has not put it aside, else
    None. `settings` is the config's plex block."""
    identity = tlsmod.read_identity((settings or {}).get("identity_dir") or "/plex-identity")
    if not identity.online_token or is_disconnected(data_dir, identity.machine_id):
        return None
    return identity


def mark_disconnected(data_dir, machine_id, listed=False):
    """Remember the machine as disconnected: coax does not serve it, and nothing reads with its token, until the
    next Connect. `listed`: its device could not be taken out of the Plex account."""
    from app.config import atomic_write
    atomic_write(_marker(data_dir), (machine_id + "\n" + ("listed\n" if listed else "")).encode("utf-8"))


def client_id(data_dir):
    """coax's stable client identifier for plex.tv, made once."""
    path = os.path.join(data_dir, "cache", "plex-client-id")
    try:
        with open(path) as handle:
            value = handle.read().strip()
        if value and all(32 <= ord(ch) <= 126 for ch in value):
            return value
        # Anything else (CR/LF inside, controls, non-ASCII) would break every header:
        # fall through and regenerate/overwrite instead of returning it forever.
    except (OSError, UnicodeDecodeError):
        pass   # a corrupt client-id file regenerates below instead of 500ing every Connect call
    value = "coax-" + uuid.uuid4().hex
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as handle:
        handle.write(value + "\n")
    os.replace(tmp, path)
    return value


class Connector:
    """The Connect button's server side. `get_settings()` is config["plex"]; `on_done()` runs after a successful
    connect (the service looks again for the claimed sidecar and its certificate), `on_disconnect()` after a
    Disconnect. `get_config()` is the whole config (Base URL for the advertised address)."""

    def __init__(self, get_settings, data_dir, session=None, plex_tv=PLEX_TV, on_done=None, sleep=time.sleep,
                 get_config=None, on_disconnect=None):
        self.get_settings = get_settings
        self.get_config = get_config
        self.on_disconnect = on_disconnect
        self.data_dir = data_dir
        self.http = session or requests.Session()
        self.http.trust_env = False
        self.plex_tv = plex_tv.rstrip("/")
        self.on_done = on_done
        self.sleep = sleep
        self._lock = threading.Lock()
        self._disconnect_lock = threading.Lock()   # serializes disconnect/undo bodies: two racers must not both DELETE the device
        self._pins = {}   # pin id -> {"created", "state", "message", "busy"}
        self._gen = 0     # bumped by disconnect/sign-out: an in-flight poll finishing after it is superseded

    # -- plex.tv

    def _headers(self, token=None, accept="application/json"):
        headers = {"Accept": accept, "X-Plex-Product": PRODUCT, "X-Plex-Client-Identifier": client_id(self.data_dir)}
        if token:
            headers["X-Plex-Token"] = token
        return headers

    def start(self):
        """A new PIN: {"pin_id", "auth_url"}. Raises ConnectError."""
        with self._lock:
            gen0 = self._gen
        try:
            resp = self.http.post(self.plex_tv + "/api/v2/pins", params={"strong": "true"}, headers=self._headers(),
                                  timeout=TIMEOUT)
        except requests.RequestException as exc:
            raise ConnectError("plex.tv did not answer (%s)" % exc.__class__.__name__) from None
        if resp.status_code not in (200, 201):
            raise ConnectError("plex.tv answered %d to a sign-in request" % resp.status_code)
        try:
            pin = resp.json()
            _raw_id, _raw_code = pin["id"], pin["code"]
            if isinstance(_raw_id, bool) or isinstance(_raw_code, bool) \
                    or not isinstance(_raw_id, (str, int)) or not isinstance(_raw_code, (str, int)) \
                    or not str(_raw_id) or not str(_raw_code):
                raise ValueError("bad pin")
            pin_id, code = str(_raw_id), str(_raw_code)
        except (ValueError, KeyError, TypeError):
            raise ConnectError("plex.tv answered something that is not a sign-in code") from None
        try:
            pin_id.encode("utf-8")
            code.encode("utf-8")
        except UnicodeError:
            raise ConnectError("plex.tv answered something that is not a sign-in code") from None
        now = time.time()
        with self._lock:
            if self._gen != gen0:
                # Disconnect landed during the plex.tv round-trip: registering this pin
                # now would resurrect a superseded connect after its pin-clear.
                raise ConnectError("This sign-in was superseded by Disconnect. Press Connect again.")
            for old in [k for k, v in self._pins.items() if now - v["created"] > PIN_LIFETIME]:
                del self._pins[old]
            self._pins[pin_id] = {"created": now, "state": "waiting", "message": "", "busy": False,
                                  "gen": self._gen}   # registration generation (scoped undo)
        query = urllib.parse.urlencode({"clientID": client_id(self.data_dir), "code": code,
                                        "context[device][product]": PRODUCT})
        return {"pin_id": pin_id, "auth_url": AUTH_PAGE + query}

    def poll(self, pin_id):
        """{"state": "waiting"|"done"|"error", "message"}. When the PIN carries the user's token, the sidecar is set
        up right here (one poll does it; polls meanwhile answer waiting)."""
        pin_id = str(pin_id)
        with self._lock:
            pin = self._pins.get(pin_id)
            if pin is None:
                return {"state": "error", "message": "This sign-in is unknown or expired. Press Connect again."}
            if pin["state"] != "waiting" or pin["busy"]:
                return {"state": pin["state"], "message": pin["message"]}
            if time.time() - pin["created"] > PIN_LIFETIME:
                pin.update(state="error", message="The sign-in expired. Press Connect again.")
                return {"state": "error", "message": pin["message"]}
            pin["busy"] = True
            gen0 = self._gen
        try:
            token = self._pin_token(pin_id)
            if not token:
                # A Disconnect may have landed during the token check: report it now
                # instead of a misleading waiting (the next poll would only say expired).
                with self._lock:
                    _gen_changed = self._gen != gen0
                    _pin_gone = pin_id not in self._pins
                if _gen_changed:
                    return {"state": "error", "message": "This sign-in was superseded by Disconnect. Press Connect again."}
                if _pin_gone:
                    return {"state": "error", "message": "This sign-in is unknown or expired. Press Connect again."}
                if time.time() - pin["created"] > PIN_LIFETIME:
                    # Lifetime crossed during the token check: expire now, not next poll.
                    pin.update(state="error", message="The sign-in expired. Press Connect again.")
                    return {"state": "error", "message": pin["message"]}
                return {"state": "waiting", "message": "Waiting for you to sign in to Plex."}
            with self._lock:
                _gen_changed = self._gen != gen0
                _pin_gone = pin_id not in self._pins
            if _gen_changed:
                # Disconnect landed while the pin was being checked: never save/claim.
                state, message = "error", "This sign-in was superseded by Disconnect. Press Connect again."
            elif _pin_gone:
                # Expiry cleanup removed the pin; no Disconnect happened (gen unchanged).
                state, message = "error", "This sign-in is unknown or expired. Press Connect again."
            else:
                message, state = self.finish(token), "done"
                with self._lock:
                    _gen_changed = self._gen != gen0
                    superseded = _gen_changed or pin_id not in self._pins
                if superseded and _gen_changed:
                    # Disconnect (a generation bump) landed during setup, but setup
                    # already claimed/furnished the sidecar: undo it so the disconnect
                    # stands. Pin-missing alone (expiry cleanup in a later start()) is
                    # NOT a supersession: finish() succeeded and stands, so the done
                    # result is reported as-is below.
                    try:
                        self._undo_finish()
                    except Exception:  # noqa: BLE001 - the superseded result still reports correctly
                        log.exception("Plex: undoing a superseded Connect setup failed")
                    state, message = "error", "This sign-in was superseded by Disconnect. Press Connect again."
        except ConnectError as exc:
            state, message = "error", str(exc)
            with self._lock:
                _gen_changed = self._gen != gen0
                _superseded = _gen_changed or pin_id not in self._pins
            if _superseded and _gen_changed:
                # Setup may have partially claimed before failing: undo like the success
                # path — only on a real Disconnect (generation change), never on
                # pin-missing alone, whose real error message stands (see success path).
                try:
                    self._undo_finish()
                except Exception:  # noqa: BLE001 - the superseded result still reports correctly
                    log.exception("Plex: undoing a superseded Connect setup failed")
                if "superseded" not in message:
                    message = "This sign-in was superseded by Disconnect. Press Connect again."
        finally:
            with self._lock:
                pin["busy"] = False
        log.info("Plex: Connect %s: %s", "finished" if state == "done" else "failed", message)
        with self._lock:
            pin.update(state=state, message=message)
        if state == "done" and self.on_done is not None:
            try:
                self.on_done()
            except Exception:  # noqa: BLE001 - the connect itself worked
                log.exception("Plex: could not look again for the sidecar after Connect")
        return {"state": state, "message": message}

    def _pin_token(self, pin_id):
        try:
            resp = self.http.get(self.plex_tv + "/api/v2/pins/" + urllib.parse.quote(pin_id, safe=""),
                                 headers=self._headers(), timeout=TIMEOUT)
        except requests.RequestException:
            return None   # a missed poll; the page asks again
        if resp.status_code == 404:
            raise ConnectError("The sign-in expired. Press Connect again.")
        if resp.status_code != 200:
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        if not isinstance(data, dict):
            raise ConnectError("plex.tv gave an unusable answer. Press Connect again.")
        token = data.get("authToken") or None
        if token:
            # Only a plain string/int token is usable: anything else (list/dict/bool/
            # float, or an unencodable string) would crash the claim request (poll
            # 500, pin stuck, garbage persisted by Account): reject it here.
            if isinstance(token, bool) or not isinstance(token, (str, int)):
                raise ConnectError("plex.tv gave an unusable sign-in token. Press Connect again.")
            token = str(token)
            if not all(33 <= ord(ch) <= 126 for ch in token):
                # Printable non-space ASCII only: it travels in an Authorization header,
                # so CR/LF/control/space/non-ASCII would break (or inject) the header.
                raise ConnectError("plex.tv gave an unusable sign-in token. Press Connect again.")
        return token

    # -- the sidecar

    def _sidecar(self):
        settings = self.get_settings() or {}
        base = (settings.get("identity_url") or "").strip().rstrip("/")
        if not base.startswith(("http://", "https://")):
            raise NoSidecar("Set the Plex sidecar address (identity URL) in Settings first.")
        return base, settings.get("identity_dir") or "/plex-identity"

    def _request(self, method, url, what, token=None, params=None, accept="application/xml"):
        try:
            resp = self.http.request(method, url, params=params, headers=self._headers(token, accept),
                                     timeout=TIMEOUT, allow_redirects=False)
        except requests.RequestException as exc:
            raise ConnectError("%s: no answer (%s)" % (what, exc.__class__.__name__)) from None
        if resp.status_code == 401 and not token:
            raise ConnectError(NOT_AUTHORIZED_HINT)
        if resp.status_code in (401, 403):
            raise Refused("%s: the answer was %d" % (what, resp.status_code))
        if resp.status_code not in (200, 201, 204):
            raise ConnectError("%s: the answer was %d" % (what, resp.status_code))
        return resp

    def _claimed(self, base, identity_dir):
        """Is the sidecar claimed? Its /identity says so without a token; its Preferences.xml is the fallback."""
        try:
            resp = self.http.get(base + "/identity", headers=self._headers(accept="application/xml"),
                                 timeout=TIMEOUT)
            if resp.status_code == 200:
                return ET.fromstring(resp.content).get("claimed") in ("1", "true")
        except (requests.RequestException, ET.ParseError):
            pass
        return tlsmod.read_identity(identity_dir).claimed

    def _device(self, identity, strict=False):
        """The id of the sidecar's device in its Plex account (asked with the sidecar's own token), or None when
        it is not listed. A failed question raises ConnectError when `strict`, else counts as not listed."""
        try:
            resp = self._request("GET", self.plex_tv + "/devices.xml", "listing the devices on your Plex account",
                                 token=identity.online_token)
            try:
                return next((d.get("id") for d in ET.fromstring(resp.content).iter("Device")
                             if d.get("clientIdentifier") == identity.machine_id), None)
            except ET.ParseError:
                raise ConnectError("plex.tv's device list could not be read") from None
        except ConnectError:
            if strict:
                raise
            return None

    def finish(self, token):
        """Claim (if needed), name and furnish the sidecar with the user's token. Returns a message for the page."""
        with self._lock:
            gen0 = self._gen
        base, identity_dir = self._sidecar()
        did = []
        # A machine Disconnect took out of the account is claimed again whatever it says of itself, unless the
        # account lists it: one only put aside never left it, and one claimed again at its start (PLEX_CLAIM) is
        # back in it. Either is still claimed, and a real sidecar refuses a second claim (seen: 401).
        identity = tlsmod.read_identity(identity_dir)
        reclaim = is_disconnected(self.data_dir, identity.machine_id) and not self._device(identity)
        if reclaim or not self._claimed(base, identity_dir):
            resp = self._request("GET", self.plex_tv + "/api/claim/token.json", "plex.tv claim code", token=token,
                                 accept="application/json")
            try:
                _data = resp.json()
                code = _data.get("token") if isinstance(_data, dict) else None
            except ValueError:
                code = None
            if not code:
                raise ConnectError("plex.tv gave no claim code")
            if isinstance(code, bool) or not isinstance(code, (str, int)):
                raise ConnectError("plex.tv gave an unusable claim code")
            try:
                str(code).encode("utf-8")
            except UnicodeError:
                raise ConnectError("plex.tv gave an unusable claim code") from None
            self._request("POST", base + "/myplex/claim", "claiming the Plex sidecar", params={"token": code})
            deadline = time.monotonic() + CLAIM_WAIT
            while not self._claimed(base, identity_dir):
                if time.monotonic() > deadline:
                    raise ConnectError("the Plex sidecar did not report itself claimed; check its log")
                self.sleep(1.0)
            did.append("claimed the Plex sidecar")
        # The name, and no allowed networks: ALLOWED_NETWORKS let coax claim it, and from now on would let anyone
        # on those networks in with any token.
        self._request("PUT", base + "/:/prefs", "naming the Plex sidecar", token=token,
                      params={"FriendlyName": "Coax", "allowedNetworks": ""})
        made = self._libraries(base, token)
        if made:
            did.append("created " + " and ".join(made))
        if self.get_config is not None:
            address = advertised(self.get_config())
            if address["url"]:
                self.advertise(address["url"], token)
        with self._lock:
            superseded = self._gen != gen0
        if superseded:
            # A Disconnect landed during setup (its marker is down): do not clear it —
            # the claim stands only until the disconnect's own undo runs (poll post-check).
            raise ConnectError("This sign-in was superseded by Disconnect. Press Connect again.")
        self._forget_disconnect()
        return ("Connected: " + ", ".join(did) + ".") if did else "Connected. The Plex sidecar was already set up."

    def _libraries(self, base, token):
        """Create the control libraries the sidecar is missing; [titles created]."""
        resp = self._request("GET", base + "/library/sections", "listing the sidecar's libraries", token=token)
        try:
            titles = {(d.get("title") or "").strip() for d in ET.fromstring(resp.content).iter("Directory")}
        except ET.ParseError:
            raise ConnectError("the Plex sidecar's library list could not be read") from None
        made = []
        for title, kind, agent, scanner, folder in CONTROL_LIBRARIES:
            if title in titles:
                continue
            self._request("POST", base + "/library/sections", "creating " + title, token=token,
                          params={"name": title, "type": kind, "agent": agent, "scanner": scanner,
                                  "language": "en-US", "location": folder})
            made.append(title)
        return made

    # -- address and disconnect

    def advertise(self, url, token=None):
        """Tell the sidecar the address the Plex apps reach Coax at (plex.tv lists it as the server's connection).
        Uses the sidecar's own token unless one is given. Raises ConnectError."""
        base, identity_dir = self._sidecar()
        token = token or tlsmod.read_identity(identity_dir).online_token
        if not token:
            raise ConnectError("the Plex sidecar is not claimed yet; press Connect")
        self._request("PUT", base + "/:/prefs", "setting the address the Plex apps use", token=token,
                      params={"customConnections": url})
        log.info("Plex: the Plex apps reach Coax at %s", url)

    def _forget_disconnect(self):
        try:
            os.remove(_marker(self.data_dir))
        except FileNotFoundError:
            pass

    def _undo_finish(self, attempt=None):
        """Undo a finish() a Disconnect superseded mid-flight: this connector's own disconnect.
        Subclasses whose finish() sets up through another connector override this."""
        return self.disconnect(force_lookup=True)

    def disconnect(self, force_lookup=False):
        with self._disconnect_lock:
            return self._disconnect_body(force_lookup=force_lookup)

    def _disconnect_body(self, force_lookup=False):
        """Remove Coax from the Plex account: the sidecar's device entry on plex.tv is deleted with the sidecar's own
        token, and coax stops serving it until the next Connect. Returns a message. Raises ConnectError.
        force_lookup (the superseded-finish undo): look the device up even when the marker says
        put-aside-and-unlisted — a claim that landed after Disconnect set the marker re-listed it."""
        with self._lock:
            self._gen += 1
            self._pins.clear()   # in-flight polls finish as superseded, never claim/save
        _base, identity_dir = self._sidecar()
        identity = tlsmod.read_identity(identity_dir)
        if not identity.machine_id:
            raise NoSidecar(identity.error or "the Plex sidecar's identity was not found")
        aside = is_disconnected(self.data_dir, identity.machine_id)
        if not identity.online_token or (aside and not force_lookup and not still_listed(self.data_dir)):
            return "Coax is not connected to Plex."
        try:
            device = self._device(identity, strict=True)
        except Refused:
            device = None   # its token no longer works: it was removed in the Plex account by hand
        if device:
            try:
                self._request("DELETE", self.plex_tv + "/devices/%s.xml" % urllib.parse.quote(device, safe=""),
                              "removing Coax from your Plex account", token=identity.online_token)
            except ConnectError as exc:
                if "404" not in str(exc):
                    raise
                device = None   # already removed (a concurrent disconnect beat us to it): the goal state
        mark_disconnected(self.data_dir, identity.machine_id)
        log.info("Plex: Disconnect: %s", "Coax removed from the Plex account" if device
                 else "Coax was no longer on the Plex account")
        if self.on_disconnect is not None:
            try:
                self.on_disconnect()
            except Exception:  # noqa: BLE001 - the disconnect itself worked
                log.exception("Plex: could not stop serving after Disconnect")
        return ("Disconnected: Coax left your Plex account." if device
                else "Disconnected: Coax was no longer on your Plex account.")
