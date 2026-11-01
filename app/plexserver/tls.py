"""The identity sidecar's name and certificate, read from its config directory (mounted read-only into coax).

Plex clients reach a server at https://<address>.<hash>.plex.direct:<port>, a name only the certificate plex.tv
issued to the claimed sidecar covers. The sidecar keeps it in Cache/cert-v2.p12, locked with
sha512("plex" + ProcessedMachineIdentifier) in hex (the derivation WonkVOD's TLS front uses). Plex renews it every
few months, so the file is watched and a new one is loaded without a restart; a bad or half-written file keeps the
last good certificate.

Preferences.xml also holds the server's online token once it is claimed: it is only ever used to ask the sidecar
itself whether the control libraries exist, and is never logged or returned.
"""

import datetime
import hashlib
import logging
import os
import secrets
import ssl
import tempfile
import threading
import time
import xml.etree.ElementTree as ET

log = logging.getLogger("coax.plex")

PMS_SUBDIR = os.path.join("Library", "Application Support", "Plex Media Server")
CERT_NAME = os.path.join("Cache", "cert-v2.p12")
CHECK_EVERY = 15.0     # seconds between looks at the certificate file (a stat, cheap)


def pms_dir(identity_dir):
    """The directory holding Preferences.xml: the sidecar's config root (its /config) or that directory itself."""
    identity_dir = identity_dir or ""
    for candidate in (os.path.join(identity_dir, PMS_SUBDIR), os.path.join(identity_dir, "Plex Media Server"),
                      identity_dir):
        if os.path.isfile(os.path.join(candidate, "Preferences.xml")):
            return candidate
    return os.path.join(identity_dir, PMS_SUBDIR)


class Identity:
    """The sidecar's Preferences.xml, the parts coax needs. `online_token` stays inside this object."""

    __slots__ = ("machine_id", "friendly_name", "claimed", "online_token", "error")

    def __init__(self, machine_id="", friendly_name="", online_token="", error=""):
        self.machine_id = machine_id
        self.friendly_name = friendly_name or "Coax"
        self.online_token = online_token
        self.claimed = bool(online_token)
        self.error = error

    def __repr__(self):   # never the token
        return "Identity(machine_id=%r, friendly_name=%r, claimed=%r)" % (self.machine_id, self.friendly_name,
                                                                          self.claimed)


def read_identity(identity_dir):
    path = os.path.join(pms_dir(identity_dir), "Preferences.xml")
    try:
        with open(path, "rb") as handle:
            root = ET.fromstring(handle.read(1024 * 1024))
    except FileNotFoundError:
        return Identity(error="the Plex sidecar's Preferences.xml was not found under %s" % (identity_dir or "?"))
    except (OSError, ET.ParseError) as exc:
        return Identity(error="the Plex sidecar's Preferences.xml cannot be read: %s" % exc)
    machine_id = (root.get("ProcessedMachineIdentifier") or "").strip()
    identity = Identity(machine_id, (root.get("FriendlyName") or "").strip(), (root.get("PlexOnlineToken") or "").strip())
    if not machine_id:
        identity.error = "the Plex sidecar has no machine identifier yet (start it once)"
    return identity


def derive_password(processed_machine_id):
    return hashlib.sha512(("plex" + processed_machine_id).encode("utf-8")).hexdigest()


_ISSUERS = {}   # caIssuers URL -> certificate (an intermediate changes rarely; fetched once per run)


def _issuers(cert, depth=3):
    """The chain above the certificate, from each certificate's Authority Information Access (fetched over HTTP,
    remembered for the run), stopping before a self-signed root, or [] when it cannot be fetched. Plex keeps only its
    own certificate in the bundle; a client needs the intermediates (Let's Encrypt YR1/YR2, then Root YR cross-signed
    by ISRG Root X1, as Plex itself sends them) to verify the server."""
    from cryptography import x509
    from cryptography.x509.oid import AuthorityInformationAccessOID, ExtensionOID
    out = []
    current = cert
    for _ in range(depth):
        if current.issuer == current.subject:
            break
        try:
            aia = current.extensions.get_extension_for_oid(ExtensionOID.AUTHORITY_INFORMATION_ACCESS).value
        except x509.ExtensionNotFound:
            break
        urls = [d.access_location.value for d in aia if d.access_method == AuthorityInformationAccessOID.CA_ISSUERS]
        if not urls:
            break
        url = urls[0]
        issuer = _ISSUERS.get(url)
        if issuer is None:
            try:
                import requests
                body = requests.get(url, timeout=15).content
                try:
                    issuer = x509.load_der_x509_certificate(body)
                except ValueError:
                    issuer = x509.load_pem_x509_certificate(body)
            except Exception as exc:  # noqa: BLE001 - a client that already knows the issuer still connects
                log.warning("Plex: could not fetch a certificate of the chain from %s: %s", url, exc)
                break
            _ISSUERS[url] = issuer
        if issuer.issuer == issuer.subject:
            break   # a root: clients have it
        out.append(issuer)
        current = issuer
    return out


def load_context(data, password, now=None):
    """An SSL server context from PKCS#12 bytes. Raises ValueError with the reason when the bundle is unusable."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.serialization import pkcs12
    try:
        key, cert, chain = pkcs12.load_key_and_certificates(data, password.encode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - a wrong password and a truncated file look alike here
        raise ValueError("the certificate cannot be opened (%s)" % exc.__class__.__name__) from None
    if key is None or cert is None:
        raise ValueError("the certificate bundle has no key or no certificate")
    spki = serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    if key.public_key().public_bytes(*spki) != cert.public_key().public_bytes(*spki):
        raise ValueError("the certificate and its key do not match")
    now = now or datetime.datetime.now(datetime.timezone.utc)
    if not cert.not_valid_before_utc <= now <= cert.not_valid_after_utc:
        raise ValueError("the certificate is not valid now (expires %s)" % cert.not_valid_after_utc.date())
    # ssl only loads a chain from files: write it out briefly, the key encrypted with a throwaway password.
    secret = secrets.token_hex(16).encode()
    pem = cert.public_bytes(serialization.Encoding.PEM)
    chain = list(chain or []) or _issuers(cert)   # Plex's bundle holds only the leaf: clients need the intermediate
    pem += b"".join(c.public_bytes(serialization.Encoding.PEM) for c in chain)
    pem += key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.BestAvailableEncryption(secret))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    fd, path = tempfile.mkstemp(prefix="coax-plex-", suffix=".pem")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(pem)
        context.load_cert_chain(path, password=secret)
    finally:
        os.unlink(path)
    return context, cert.not_valid_after_utc


class CertStore:
    """The current SSL context for the listener, reloaded when the sidecar's certificate file changes."""

    def __init__(self, get_identity_dir, clock=time.monotonic, now=None):
        self.get_identity_dir = get_identity_dir
        self.clock = clock
        self.now = now or (lambda: datetime.datetime.now(datetime.timezone.utc))
        self._lock = threading.Lock()     # guards the look schedule only
        self._reload = threading.Lock()   # one reload at a time
        self._context = None
        self._signature = None
        self._checked = None
        self.expires = None
        self.error = "not loaded yet"
        self.identity = Identity(error="not read yet")

    def path(self):
        """Cache/cert-v2.p12 on newer Plex builds, Cache/certificate.p12 on others (1.43.5 writes that one)."""
        base = pms_dir(self.get_identity_dir())
        for name in (CERT_NAME, os.path.join("Cache", "certificate.p12")):
            if os.path.isfile(os.path.join(base, name)):
                return os.path.join(base, name)
        return os.path.join(base, CERT_NAME)

    def context(self, force=False):
        """The current context. A reload (which may fetch the chain over the network) runs outside `_lock`, so new
        connections keep the current certificate meanwhile instead of waiting for it."""
        with self._lock:
            now = self.clock()
            due = force or self._checked is None or now - self._checked >= CHECK_EVERY
            if due:
                self._checked = now
            current = self._context
        if not due:
            return current
        if not self._reload.acquire(blocking=force or current is None):
            return current   # another thread is reloading: the current certificate serves until it is done
        try:
            self._refresh()
            if self.expired():
                # Plex renews it only while the sidecar runs and reaches plex.tv; the file is read on every
                # look from now on, so a renewal is picked up at once
                self._fail("the certificate expired on %s: start the Plex sidecar so Plex can renew it"
                           % self.expires.date())
        finally:
            self._reload.release()
        return self._context

    def expired(self):
        """The loaded certificate's time has passed (it was valid when it was loaded)."""
        return self._context is not None and self.expires is not None and self.now() > self.expires

    def _refresh(self):
        identity_dir = self.get_identity_dir()
        self.identity = read_identity(identity_dir)
        path = self.path()
        try:
            stat = os.stat(path)
        except OSError:
            self._fail("no certificate yet at %s: claim the Plex sidecar first" % path)
            return
        signature = (path, stat.st_mtime_ns, stat.st_size, self.identity.machine_id)
        if signature == self._signature:
            return
        if not self.identity.machine_id:
            self._fail(self.identity.error or "the Plex sidecar has no machine identifier")
            return
        try:
            with open(path, "rb") as handle:
                data = handle.read(1024 * 1024)
            context, expires = load_context(data, derive_password(self.identity.machine_id))
        except (OSError, ValueError) as exc:
            self._fail(str(exc))
            return
        reloaded = self._context is not None
        self._context, self._signature, self.expires, self.error = context, signature, expires, ""
        log.info("Plex: %s the certificate (valid until %s)", "reloaded" if reloaded else "loaded", expires.date())

    def _fail(self, reason):
        # A renewal caught half-written fails once and is read again on the next look; until then the old one serves.
        if reason != self.error:
            log.warning("Plex: %s%s", reason, "; keeping the current certificate" if self._context else "")
        self.error = reason
        self._signature = None

    def status(self):
        return {"cert_ok": self._context is not None and not self.expired(), "cert_error": self.error,
                "cert_expires": self.expires.isoformat() if self.expires else None}
