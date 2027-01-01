"""Opt-in remote pairing. The service receives a derived registration credential,
never the server key, account password, TV secret or resulting device token.
"""
import hashlib
import hmac
import logging
import re
import threading
import time

import requests

from app.config import remote_origin

log = logging.getLogger("coax.discovery")
SERVICE = "https://pair.streams.media"


class Unavailable(Exception):
    pass


class LostRegistration(Unavailable):
    """The service has not consumed the code."""


class ClaimLimited(Unavailable):
    """The directory rejected the request before reading the code."""


class Discovery:
    def __init__(self, app):
        self.app = app
        self.key = hmac.digest(app.identity["key"].encode(), b"coax remote registration v1", "sha256").hex()
        self.handle = hashlib.sha256(self.key.encode()).hexdigest()
        self.generation = app.store.discovery_generation
        self.published = ""
        self.tunnel_mode = None
        self.until = 0
        self.remove_until = 0
        self.withdrawing = False
        self.wake = threading.Event()
        self.stopped = False

    def _target(self, *, check_accounts=True):
        """Return the eligible origin, tunnel mode and whether cloudflared is restarting."""
        access = self.app.store.get()["access"]
        if not access["remote_discovery"] or (check_accounts and self.app.users.none_made()):
            return "", None, False
        if access["remote_url"]:
            return remote_origin(access["remote_url"]), None, False
        state = self.app.tunnel.status() if self.app.tunnel else {}
        mode = state.get("mode", "free")
        if state.get("state") == "connected" and mode != "off":
            return remote_origin(state.get("url")), mode, False
        if state.get("state") in ("starting", "restarting") and mode != "off":
            # Only account tunnels keep a stable address across restarts.
            if mode == self.tunnel_mode == "account" and self.published:
                if remote_origin("https://" + state.get("hostname", "")) == self.published:
                    return self.published, mode, True
            # Withdraw any previous address while the new tunnel comes up.
            return "", mode, True
        return "", None, False

    def call(self, path, **body):
        if not SERVICE.startswith("https://"):
            raise Unavailable(f"{path} requires HTTPS")
        try:
            r = requests.post(SERVICE + path, json=dict(body, key=self.key), timeout=5, allow_redirects=False)
            if r.status_code == 400 and path == "/claim":
                return {}
            if path == "/claim" and r.status_code == 410:
                # The directory lost our registration before local renewal.
                self.until = 0
                self.wake.set()
                raise LostRegistration("/claim HTTP 410")
            if path in ("/claim", "/redeem") and r.status_code == 429:
                raise ClaimLimited(f"{path} HTTP 429")
            if r.status_code != 200:
                raise Unavailable(f"{path} HTTP {r.status_code}")
            data = r.json()
            if isinstance(data, dict):
                return data
        except (requests.RequestException, ValueError) as exc:
            raise Unavailable(f"{path} {type(exc).__name__}") from None
        raise Unavailable(f"{path} invalid response")

    def _withdraw(self):
        # Do not let a renewed address expose an old ready ticket after a
        # failed removal. A lease can expire well before its last ticket.
        self.withdrawing = True
        if time.monotonic() < self.remove_until:
            self.call("/remove")
        self.remove_until = 0
        self.withdrawing = False

    def sync(self):
        # An off/on cycle may be invisible to the wake event, even during a
        # successful renewal. Withdraw the previous registration before reuse.
        generation = self.app.store.discovery_generation
        if generation != self.generation or self.withdrawing:
            self.published, self.until, self.tunnel_mode = "", 0, None
            self.app.links.cancel_all_remote()
            self._withdraw()
            self.generation = generation
        url, mode, restarting = self._target()
        if restarting and url:
            self.until = 0
            return
        if self.published and url != self.published:
            self.published, self.until = "", 0
            self.app.links.cancel_all_remote()
        if not url:
            self._withdraw()
            if not restarting and self.app.store.get()["access"]["remote_discovery"]:
                return "check that an account exists and the tunnel or public HTTPS address is available"
            return
        now = time.monotonic()
        if url != self.published or now >= self.until - 180:
            # Even a lost response may have registered this server.
            self.remove_until = now + 305 + 600  # lease and request margin, then the last possible ticket
            self.call("/register", id=self.app.identity["id"], url=url)
            if generation != self.app.store.discovery_generation:
                self.wake.set()
                return
            self.published, self.until = url, now + 295
        self.tunnel_mode = mode

    def registration(self, *, check_accounts=True):
        """Keep the eligible address during a renewal lapse, but suspend redemption."""
        generation = self.generation
        url = self.published
        target, _, restarting = self._target(check_accounts=check_accounts)
        if not url or url != target or generation != self.app.store.discovery_generation:
            return "", False
        return url, not restarting and time.monotonic() < self.until

    def active_url(self):
        url, active = self.registration()
        return url if active else ""

    def active(self):
        return bool(self.active_url())

    def claim(self, code):
        if not self.active():
            raise Unavailable("/claim no active registration")
        started = time.monotonic()
        answer = self.call("/claim", code=code, version=2)
        if not answer:
            return None
        proof, remaining = answer.get("proof"), answer.get("remaining")
        if not (isinstance(proof, str) and re.fullmatch("[0-9a-f]{64}", proof)
                and type(remaining) is int and 0 < remaining <= 600):
            raise Unavailable("/claim invalid response")
        # The Worker reports whole seconds. Use request start, not receipt, and
        # allow for its subsecond clock rounding; never extend the original grant.
        deadline = started + remaining - 1
        if deadline <= time.monotonic():
            raise Unavailable("/claim expired")
        return proof, deadline

    def redeem(self, proof):
        """Serialize cancellation with redemption at the directory; no TV secret leaves coax."""
        try:
            self.call("/redeem", proof=proof, version=2)
            return "ready"
        except ClaimLimited:
            return "slow_down"
        except Unavailable as exc:
            log.warning("Remote TV redemption unavailable (%s).", exc)
            return "expired"   # a lost answer may already have consumed the grant

    def start(self):
        self.app.store.listeners.append(lambda old, new: self.wake.set())
        threading.Thread(target=self.run, name="remote-discovery", daemon=True).start()

    def run(self):
        previous = None
        while not self.stopped:
            self.wake.clear()
            try:
                failure = self.sync()
                if previous and failure is None:
                    if self.active():
                        log.info("Remote discovery sync recovered.")
                    elif self.app.store.get()["access"]["remote_discovery"]:
                        # A tunnel still starting or restarting has not registered yet.
                        failure = previous
            except Unavailable as exc:
                failure = str(exc)
            except Exception as exc:  # noqa: BLE001 - never log request details or credentials
                failure = type(exc).__name__
            if failure != previous:
                if failure is not None:
                    log.warning("Remote discovery unavailable (%s). Retrying.", failure)
                previous = failure
            self.wake.wait(15)
