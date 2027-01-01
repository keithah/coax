"""Read bridge-wide usage without making Status wait for a provider."""
from collections import Counter
from dataclasses import dataclass, field
import json
import logging
import re
import threading
import time
from urllib.parse import urljoin, urlsplit

import requests

from .providers import net
from .providers.fastchannels import is_bridge, http_origin, playlist_url

log = logging.getLogger("coax.providers")
_lock = threading.Lock()
_pending = {}
_retired = set()
_cache = {}


class _Unsupported(ValueError):
    pass


def summarize(data):
    if not isinstance(data, dict) or not isinstance(data.get("tunes"), dict):
        raise _Unsupported("missing bridge tunes")
    slots = data.get("slots")
    if slots is not None and not isinstance(slots, dict):
        raise _Unsupported("invalid bridge slots")
    clients = Counter()
    live = 0
    for tune in data["tunes"].values():
        if not isinstance(tune, dict):
            continue
        if not tune.get("active", tune.get("status") in ("starting", "running")):
            continue
        if tune.get("kind") == "fc":
            live += 1
        elif tune.get("kind") == "direct":
            label = tune.get("client_name")
            if not isinstance(label, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_. -]{0,47}", label):
                label = "Direct client (unknown)"
            clients[label] += 1
    if live or clients:
        pool = (slots or {}).get("shared")
        return {"live": live, "clients": dict(clients), "shared": isinstance(pool, dict) or pool is True}


@dataclass
class _Reading:
    retry_at: float
    good: float | None = None
    result: dict | None = None
    failures: int = 0
    start_failed: bool = False
    # Keep the warning window across brief recoveries, independently of the retry state.
    notices: dict = field(default_factory=dict)
    reported: set = field(default_factory=set)

    def should_report(self, reason, now):
        if reason in self.reported or now - self.notices.get(reason, float("-inf")) < 60:
            return False
        self.notices[reason] = now
        self.reported.add(reason)
        return True


class _RefusedRedirect(ValueError):
    pass


class _Redirect(Exception):
    pass


def _check_status(response, **kwargs):
    # Requests otherwise consumes a redirect body even with allow_redirects=False.
    if response.is_redirect:
        response.close()
        raise _Redirect(response.headers["Location"])


def _read(url, provider):
    authority = urlsplit(url).netloc
    deadline = time.monotonic() + 2
    for _ in range(4):
        with requests.Session() as session:
            session.hooks["response"].append(_check_status)
            try:
                with net.send("GET", url, provider, label="bridge status", deadline=deadline,
                              follow=False, stream=True, session=session) as response:
                    if response.status_code != 200:
                        return response.status_code, None
                    return 200, summarize(net.read_json(response, deadline, "bridge status", limit=1 << 20))
            except _Redirect as redirect:
                try:
                    target = urljoin(url, str(redirect))
                    old, new = http_origin(urlsplit(url)), http_origin(urlsplit(target))
                except ValueError:
                    raise _RefusedRedirect("malformed bridge redirect") from None
                upgrade = old == ("http", old[1], 80) and new == ("https", old[1], 443)
                if old != new and not upgrade:
                    raise _RefusedRedirect("unsafe bridge redirect") from None
                # Keep configured Basic auth only after validating the target. Ignore supplied userinfo.
                dest = urlsplit(target)
                credentials, sep, _ = authority.rpartition("@")
                url = dest._replace(netloc=credentials + sep + dest.netloc.rsplit("@", 1)[-1]).geturl()
    raise _RefusedRedirect("too many bridge redirects")


def _reason(exc):
    # Only fixed diagnostics may enter Logs. Transport errors can include credentialed URLs.
    if isinstance(exc, (_Unsupported, _RefusedRedirect)):
        return str(exc)
    if isinstance(exc, json.JSONDecodeError):
        return "invalid JSON"
    if isinstance(exc, net.ProviderError):
        if str(exc).startswith("bridge status took too long"):
            return "deadline exceeded"
        if str(exc).startswith("bridge status response is larger"):
            return "response exceeds 1 MiB"
        if isinstance(exc.__context__, requests.RequestException):
            return type(exc.__context__).__name__
    return type(exc).__name__


def _refresh(url, provider, line_id, started):
    status, result = None, None
    unsupported = refused = False
    try:
        status, result = _read(url, provider)
        reason = "HTTP %d" % status
        unsupported = status in (404, 410)
        refused = status in (401, 403)
    except Exception as exc:
        unsupported = isinstance(exc, (_Unsupported, json.JSONDecodeError))
        refused = isinstance(exc, _RefusedRedirect)
        reason = _reason(exc)
    with _lock:
        now = time.monotonic()
        if _pending.get(url) != started:
            _retired.discard(url)
            return  # A replacement owns this endpoint. Discard the old response.
        previous = _cache.get(url, _Reading(0))
        warn = status != 200 and previous.should_report(reason, now)
        notices = {key: at for key, at in previous.notices.items() if now - at < 60}
        if status == 200:
            _cache[url] = _Reading(now + 2, now, result, notices=notices)
        else:
            # Retry a known bridge promptly after a restart. Throttle persistent failures.
            delay = min(15 if previous.good is not None else 60, 2 << min(previous.failures, 5))
            if refused or (unsupported and previous.good is None):
                delay = 60
            _cache[url] = _Reading(now + delay, previous.good, previous.result, previous.failures + 1,
                                   notices=notices, reported=previous.reported)
        _pending.pop(url, None)
    if status == 200 and previous.reported:
        log.info("Bridge status recovered for %s of provider %s", line_id, provider.get("id"))
    if warn:
        report = log.info if unsupported and previous.good is None else log.warning
        report("Bridge status unavailable for %s of provider %s (%s)", line_id, provider.get("id"), reason)


def expire():
    """Drop history even when no enabled bridge remains."""
    with _lock:
        now = time.monotonic()
        for endpoint, entry in list(_cache.items()):
            if endpoint not in _pending and now >= entry.retry_at + 300:
                del _cache[endpoint]
            elif entry.good is not None and now - entry.good >= 15:
                entry.result = None


def activity(line, provider, seen):
    """Report each bridge once across all enabled playlist aliases in this Status response."""
    if not is_bridge(line.get("id")) or not line.get("enabled", True):
        return None
    if not isinstance(line.get("server"), str) or not line["server"].strip():
        return None
    try:
        parts = urlsplit(playlist_url(line))
        prefix, _, name = parts.path.rpartition("/")
        if parts.scheme not in ("http", "https") or not parts.hostname or parts.port == 0 or name not in (
                "channels.m3u8", "channels.m3u", "playlist.m3u"):
            return None
        key = (http_origin(parts), parts.username, parts.password, prefix)
    except (ValueError, AttributeError, TypeError):
        return None  # A malformed legacy address must not break Status.
    if key in seen:
        return None
    seen.add(key)
    url = parts._replace(path=prefix + "/health", query="", fragment="").geturl()
    return _schedule(url, provider, line["id"])


def _schedule(url, provider, line_id):
    warning = None
    with _lock:
        now = time.monotonic()
        reading = _cache.get(url, _Reading(now))
        # Requests cannot interrupt DNS or trickled headers at an exact wall-clock deadline.
        # Permit one replacement after a prolonged stall, with at most two workers per URL.
        started = _pending.get(url)
        delayed = started is not None and now - started > 2
        if delayed:
            if reading.should_report("delayed", now):
                _cache[url] = reading
                warning = "Bridge status delayed"
            if now - started >= 30 and url not in _retired:
                _retired.add(url)
                del _pending[url]
        if now >= reading.retry_at and url not in _pending:
            _pending[url] = now
            try:
                threading.Thread(target=_refresh, args=(url, provider, line_id, now),
                                 daemon=True, name="bridge-status").start()
            except RuntimeError:
                _pending.pop(url, None)
                reading.retry_at = now + 2
                if reading.should_report("thread", now):
                    warning = "Could not start bridge status thread"
                reading.start_failed = True
                _cache[url] = reading
        result = reading.result
        if result and (reading.failures or reading.start_failed or now - reading.good >= 13 or delayed):
            result = dict(result, stale=True)
    if warning:
        log.warning("%s for %s of provider %s", warning, line_id, provider["id"])
    return result
