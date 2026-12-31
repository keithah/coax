"""Opt-in remote pairing. The service receives a derived registration credential,
never the server key, account password, TV secret or resulting device token.
"""
import hashlib
import hmac
import logging
import os
import re
import threading
import time
from urllib.parse import urlsplit

import requests

log = logging.getLogger("coax.discovery")
SERVICE = os.environ.get("COAX_PAIR_SERVICE", "https://pair.streams.media").rstrip("/")


class Unavailable(Exception):
    pass


class LostRegistration(Unavailable):
    """The service has not consumed the code."""


class Discovery:
    def __init__(self, app):
        self.app = app
        self.key = hmac.digest(app.identity["key"].encode(), b"coax remote registration v1", "sha256").hex()
        self.handle = hashlib.sha256(self.key.encode()).hexdigest()
        self.published = ""
        self.until = 0
        self.remove_until = 0
        self.wake = threading.Event()
        self.stopped = False
        self.invalid_address = False

    def address(self):
        if not self.app.store.get()["access"].get("remote_discovery") or self.app.users.none_made():
            return ""
        fixed = os.getenv("COAX_REMOTE_URL", "").rstrip("/")
        if fixed:
            url = self.fixed_address(fixed)
            if not url and not self.invalid_address:
                log.warning("Remote discovery needs a public HTTPS origin in COAX_REMOTE_URL.")
            self.invalid_address = not url
            return url
        state = self.app.tunnel.status() if self.app.tunnel else {}
        return state.get("url", "") if state.get("state") == "connected" else ""

    @staticmethod
    def fixed_address(fixed):
        # Reject credentials, paths and query strings before any registration leaves coax.
        try:
            parts = urlsplit(fixed)
            host, port = parts.hostname, parts.port
        except ValueError:
            return ""
        if not host or not re.fullmatch(r"[a-z0-9.-]+\.(?:[a-z]{2,}|xn--[a-z0-9-]{1,59})", host):
            return ""
        if host.endswith((".local", ".internal", ".lan", ".home", ".localhost")):
            return ""
        if fixed.lower() != "https://" + host + (f":{port}" if port else ""):
            return ""
        return "https://" + host + (f":{port}" if port and port != 443 else "")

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
            if r.status_code != 200:
                raise Unavailable(f"{path} HTTP {r.status_code}")
            data = r.json()
            if isinstance(data, dict):
                return data
        except (requests.RequestException, ValueError) as exc:
            raise Unavailable(f"{path} {type(exc).__name__}") from None
        raise Unavailable(f"{path} invalid response")

    def sync(self):
        url = self.address()
        if self.published and url != self.published:
            self.published, self.until = "", 0
            self.app.links.cancel_all_remote()
        if not url:
            if time.monotonic() < self.remove_until:
                self.call("/remove")
                self.remove_until = 0
            return
        now = time.monotonic()
        if url != self.published or now >= self.until - 180:
            # Even a lost response may have registered this server.
            self.remove_until = now + 305
            self.call("/register", id=self.app.identity["id"], url=url)
            self.published, self.until = url, now + 295

    def active_url(self):
        url = self.published
        return url if url and url == self.address() and time.monotonic() < self.until else ""

    def active(self):
        return bool(self.active_url())

    def claim(self, code):
        if not self.active():
            raise Unavailable("/claim no active registration")
        proof = self.call("/claim", code=code).get("proof")
        if isinstance(proof, str) and re.fullmatch("[0-9a-f]{64}", proof):
            return proof
        return None

    def start(self):
        self.app.store.listeners.append(lambda old, new: self.wake.set())
        threading.Thread(target=self.run, name="remote-discovery", daemon=True).start()

    def run(self):
        previous = None
        while not self.stopped:
            self.wake.clear()
            try:
                self.sync()
                failure = None
            except Unavailable as exc:
                failure = str(exc)
            except Exception as exc:  # noqa: BLE001 - never log request details or credentials
                failure = type(exc).__name__
            if failure != previous:
                if failure is None:
                    log.info("Remote discovery sync recovered.")
                else:
                    log.warning("Remote discovery unavailable (%s). Retrying.", failure)
                previous = failure
            self.wake.wait(15)
