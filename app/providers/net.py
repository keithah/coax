"""Shared HTTP helpers for provider downloads: retries, backoff, user agent, redaction."""

import json
import logging
import re
import socket
import threading
import time
import urllib.parse

import requests

log = logging.getLogger("coax.providers")

# Many IPTV panels reject the default python-requests agent, so a player-like
# agent is used unless the provider sets its own.
from app import USER_AGENT as DEFAULT_USER_AGENT

# (connect, read) timeouts in seconds.
TIMEOUT = (10, 60)
RETRIES = 3
BACKOFF_SECONDS = 2.0

# Status codes worth retrying: timeouts, rate limits, server errors.
RETRY_STATUSES = {408, 425, 429, 500, 502, 503, 504, 509, 520, 521, 522, 523, 524}

# Overridable by tests so retries do not actually wait.
sleep = time.sleep

# Where provider traffic leaves the house (app/egress.py). main.py points this at the config store; without it
# every request goes direct, which is what coax did before the setting existed.
EGRESS = None
# Which address a provider is actually playing on, when it has a live stream. main.py points this at the hub; it
# answers _NO_LIVE when nothing of that provider is on air, so a download follows a stream's route only when one
# exists and otherwise takes the current config.
LIVE_EGRESS = None


NO_LIVE = object()       # the hub has no live stream for this provider, so the config decides


def proxies_for(provider_id=None, settings=None, kind=None):
    """requests proxies for the endpoint this provider should use now, or None for a direct connection.

    Per provider, because the whole point of the setting is that one panel can be fast through one VPN and awful
    through another. A download with no provider (a guide source, a logo) has no assignment of its own and goes
    direct, which is also what every request did before this setting existed.

    While a stream of that provider is on air, its route wins: a provider must never be reached from two addresses
    at once, because its session, redirects and cached segments belong to the address the tune used. Otherwise the
    config decides, which is what makes a newly saved choice apply to the next tune.

    `kind` is the provider's type: a direct-only type (FastChannels) always goes direct. When a caller
    does not pass it, it is read from the config with the egress settings, so a kind-less call for a
    FastChannels provider still cannot come back with warp (or any endpoint).
    """
    from app import egress as egressmod

    if egressmod.direct_only(kind):
        return None

    live = LIVE_EGRESS
    if live is not None and provider_id:
        try:
            on_air = live(provider_id)
            if on_air is not NO_LIVE:
                return egressmod.proxies_of(on_air or None)
        except Exception:  # noqa: BLE001 - a route lookup must never break a download
            pass
    if settings is None:
        if EGRESS is None:
            return None
        try:
            cfg = EGRESS.get() or {}
            settings = cfg.get("egress")
            if kind is None and provider_id:
                kind = next((p.get("type") for p in cfg.get("providers") or []
                             if str(p.get("id")) == str(provider_id)), None)
                if egressmod.direct_only(kind):
                    return None
        except Exception:  # noqa: BLE001 - a config read must never break a download
            return None
    if not provider_id:
        return None
    _, socks = egressmod.endpoint_for(settings, provider_id, kind=kind)
    return egressmod.proxies_of(socks)



class ProviderError(Exception):
    """A provider could not be reached or returned something unusable."""


class ResponseTooLarge(ProviderError):
    """The response exceeded the caller's byte limit."""


def user_agent(provider):
    return DEFAULT_USER_AGENT


def secrets_of(provider):
    """Every credential configured on the provider (line usernames and passwords, plus any
    username/password/token in its M3U address), for redaction."""
    out = [provider["external_token"]] if provider.get("external_token") else []
    for line in provider.get("lines") or []:
        out += [line.get("password") or "", line.get("username") or ""]
    try:
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(provider.get("m3u_url") or "").query)
        for key in ("username", "user", "password", "pass", "token", "api_key"):
            out += query.get(key) or []
    except Exception:  # noqa: BLE001 - a malformed address adds nothing; patterns below still mask
        pass
    return out


_QUERY_PASSWORD = re.compile(r"((?:password|token|api_key|username)=)[^&\s'\"]*", re.IGNORECASE)
_PATH_CREDENTIALS = re.compile(r"(/(?:live|movie|series)/)[^/\s'\"]+/[^/\s'\"]+/", re.IGNORECASE)


def redact(text, secrets=()):
    """Remove credentials from text that may contain URLs (error messages, logs): query and
    Xtream path credentials by pattern, then any configured secret (passwords and usernames)
    of 4+ characters wherever it appears."""
    text = _QUERY_PASSWORD.sub(r"\1********", str(text))
    text = _PATH_CREDENTIALS.sub(r"\1********/", text)
    for secret in secrets:
        # Very short secrets would mangle unrelated text; the pattern rules cover most cases.
        if secret and len(secret) >= 4:
            text = text.replace(secret, "********")
    return text


def _remaining(deadline, label):
    """Seconds left before a monotonic deadline; raises ProviderError once it has passed."""
    if deadline is None:
        return None
    left = deadline - time.monotonic()
    if left <= 0:
        raise ProviderError("%s took too long (overall deadline exceeded)" % label)
    return left


def _timeout(deadline, label):
    left = _remaining(deadline, label)
    if left is None:
        return TIMEOUT
    return (min(TIMEOUT[0], left), min(TIMEOUT[1], left))


def get(url, provider, params=None, stream=False, label="request", deadline=None, sensitive_url=False,
        cookies=None):
    """GET with retries and exponential backoff. Returns a successful Response.

    deadline: optional time.monotonic() value; retries, backoff and timeouts never go past it.
    cookies: a cookie jar, each cookie sent only to the site that set it.
    Raises ProviderError with a redacted, human readable message on final failure.
    """
    secrets = secrets_of(provider)
    headers = {"User-Agent": user_agent(provider)}
    proxies = proxies_for((provider or {}).get("id"), kind=(provider or {}).get("type"))
    last_error = "unknown error"
    for attempt in range(1, RETRIES + 1):
        timeout = _timeout(deadline, label)
        try:
            resp = requests.get(url, params=params, headers=headers, timeout=timeout, stream=stream,
                                proxies=proxies, cookies=cookies)
        except requests.RequestException as exc:
            # A signed playlist can carry credentials anywhere in its path or query.
            last_error = type(exc).__name__ if sensitive_url else "%s: %s" % (type(exc).__name__, exc)
        else:
            if resp.status_code < 400:
                return resp
            resp.close()
            last_error = "HTTP %d" % resp.status_code
            if resp.status_code in (401, 403):
                raise ProviderError("%s rejected (HTTP %d): check the username, password and user agent"
                                    % (label, resp.status_code))
            if resp.status_code not in RETRY_STATUSES:
                raise ProviderError("%s failed: HTTP %d" % (label, resp.status_code))
        if attempt < RETRIES:
            delay = BACKOFF_SECONDS * (2 ** (attempt - 1))
            left = _remaining(deadline, label) if deadline is not None else None
            if left is not None and delay >= left:
                break
            log.warning("%s failed (attempt %d/%d): %s; retrying in %.0fs",
                        label, attempt, RETRIES, redact(last_error, secrets), delay)
            sleep(delay)
    raise ProviderError("%s failed after %d attempts: %s" % (label, RETRIES, redact(last_error, secrets)))


def send(method, url, provider, json_body=None, label="request", deadline=None, data=None, headers=None,
         follow=True, stream=False, session=None, proxies=None, cookies=None):
    """One request with a body (PATCH, POST, ...), no retries: a repeated write is not always harmless. data is a raw
    body, headers go beside the user agent, follow=False answers a redirect as it came. session is a requests.Session
    to send through in place of a new one. proxies: instead of the provider's own route. cookies: a cookie jar, each
    cookie sent only to the site that set it.

    Same user agent, redaction and egress route as get(). Returns the Response whatever its status, so the caller
    decides what a refusal means; raises ProviderError only when the server cannot be reached.
    """
    secrets = secrets_of(provider)
    headers = dict(headers or {}, **{"User-Agent": user_agent(provider)})
    try:
        return (session or requests).request(method, url, json=json_body, data=data, headers=headers, stream=stream,
                                cookies=cookies,
                                allow_redirects=follow, timeout=_timeout(deadline, label),
                                proxies=proxies or proxies_for((provider or {}).get("id"),
                                                               kind=(provider or {}).get("type")))
    except requests.RequestException as exc:
        raise ProviderError("%s failed: %s" % (label, redact("%s: %s" % (type(exc).__name__, exc), secrets)))


def _abort_response(resp):
    """Shut the response's socket down so a blocked read wakes at the deadline. Closing a
    socket from another thread does not interrupt a read on every platform; shutdown does."""
    raw = getattr(resp, "raw", None)
    sock = getattr(getattr(raw, "_connection", None), "sock", None)
    if sock is None:
        fp = getattr(raw, "_fp", None)   # http.client.HTTPResponse -> BufferedReader -> SocketIO
        sock = getattr(getattr(getattr(fp, "fp", None), "raw", None), "_sock", None)
    if sock is not None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
    try:
        resp.close()
    except Exception:  # noqa: BLE001 - the deadline error is what matters
        pass


def iter_body(resp, deadline, label, chunk_size=64 * 1024):
    """Yield decoded body chunks of a streamed Response, stopping at a wall-clock deadline.

    Uses read1 so a trickling server returns small chunks quickly instead of blocking until a
    full chunk arrives; the deadline is checked between chunks, so the overrun is bounded by
    one per-read timeout. Raises ProviderError when the deadline passes.
    """
    raw = getattr(resp, "raw", None)
    read1 = getattr(raw, "read1", None)
    # An older urllib3 has no read1, so iter_content reads a whole chunk at a time and a trickling
    # server can block past the overall deadline. A timer shuts the socket down at the deadline
    # to wake that read (the translate below turns its error into the deadline error).
    timed_out = threading.Event()
    watchdog = None
    if read1 is None and deadline is not None:
        left = deadline - time.monotonic()
        if left <= 0:
            _abort_response(resp)
            raise ProviderError("%s took too long (overall deadline exceeded)" % label)

        def expire():
            timed_out.set()
            _abort_response(resp)

        watchdog = threading.Timer(left, expire)
        watchdog.daemon = True
        watchdog.start()
    try:
        if read1 is None:
            source = resp.iter_content(chunk_size=chunk_size)
        else:
            def source_gen():
                while True:
                    chunk = read1(chunk_size, decode_content=True)
                    if not chunk:
                        return
                    yield chunk
            source = source_gen()
        try:
            for chunk in source:
                if timed_out.is_set() or (deadline is not None and time.monotonic() > deadline):
                    resp.close()
                    raise ProviderError("%s took too long (overall deadline exceeded)" % label)
                yield chunk
            if timed_out.is_set():
                raise ProviderError("%s took too long (overall deadline exceeded)" % label)
        except ProviderError:
            raise
        except Exception:
            if timed_out.is_set():
                raise ProviderError("%s took too long (overall deadline exceeded)" % label) from None
            raise
    finally:
        if watchdog is not None:
            watchdog.cancel()


def read_within(response, seconds, label, limit=64 << 20):
    """Read a urllib response's whole body within `seconds` overall (and a byte limit). The socket timeout only
    bounds one read: a server sending a few bytes at a time otherwise holds its caller for as long as it likes."""
    end, parts, size = time.monotonic() + seconds, [], 0
    while True:
        chunk = response.read(65536)
        if not chunk:
            return b"".join(parts)
        parts.append(chunk)
        size += len(chunk)
        if size > limit:
            raise OSError("%s response is larger than %d bytes" % (label, limit))
        if time.monotonic() > end:
            raise TimeoutError("%s took longer than %d s" % (label, seconds))


def read_json(resp, deadline, label, limit=64 << 20):
    """Parse a streamed response body as JSON within an overall deadline and byte limit.
    Raises ValueError on bad JSON, ProviderError on deadline/limit (via read_body)."""
    return json.loads(read_body(resp, deadline, label, limit).decode("utf-8", "replace"))


def get_json(fetch, deadline, label):
    """fetch() (a streamed get()) and its bounded JSON body as one step: a body that stalls or breaks after
    the headers is asked for again like a failed request, and ends as a ProviderError. Bad JSON (ValueError),
    the deadline and the byte limit are final."""
    for attempt in range(1, RETRIES + 1):
        resp = fetch()
        try:
            return read_json(resp, deadline, label)
        except (ProviderError, ValueError):
            raise
        except Exception as exc:  # noqa: BLE001 - urllib3 raises its own errors from a raw read
            if attempt == RETRIES:
                raise ProviderError("%s failed after %d attempts: %s: %s" % (label, RETRIES, type(exc).__name__, exc))
            log.warning("%s body not read (attempt %d/%d): %s; asking again", label, attempt, RETRIES,
                        type(exc).__name__)
        finally:
            resp.close()


def read_body(resp, deadline, label, limit=None):
    """Read a whole streamed body within the deadline (and an optional byte limit)."""
    parts = []
    size = 0
    for chunk in iter_body(resp, deadline, label):
        parts.append(chunk)
        size += len(chunk)
        if limit is not None and size > limit:
            raise ResponseTooLarge("%s response is larger than %d bytes" % (label, limit))
    return b"".join(parts)
