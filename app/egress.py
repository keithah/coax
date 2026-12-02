"""Egress: which VPN path each provider's traffic leaves by.

An endpoint is a SOCKS5 listener on the loopback address: Gluetun's own proxy (one Gluetun container per VPN
provider or exit location, so `gluetun-mullvad-nl` and `gluetun-proton-us` are two endpoints) or the Cloudflare
WARP sidecar. Endpoints are user-managed containers; coax only talks to their SOCKS port, so nothing here starts
or stops anything.

The decision is per provider, not global: one IPTV panel can be fast through Mullvad and hopeless through WARP,
while another is the reverse. So coax keeps a score for every (provider, endpoint) pair and each provider is
pinned to its own best reachable path. All of one provider's traffic uses one address at a time; different
providers may sit on different addresses, which is correct because the provider is what sees the address.

Why the score is shaped the way it is (this is the part worth reading):

An IPTV panel publishes at 1.00x real time and stalls are what break a stream, not peak bandwidth. A path that
averages 40 Mbit/s but hitches every few seconds is worse than a steady 12 Mbit/s. So the score is dominated by
consistency, not speed:

  - consistency (45%): how evenly a series of small requests completes. HLS segments arrive on a cadence; a path
    whose fetch times swing wildly will drop behind the playlist even though each request "worked".
  - first byte (25%): time to first byte dominates tune latency, and its first-request cost (DNS, TLS, CDN cold
    start) is measured separately because that is what the viewer waits for at a tune.
  - headroom (20%): a burst read against the provider's own stream bitrate, so "enough for this provider" is
    judged, not "as much as possible".
  - recovery (10%): how quickly the path answers after one deliberately aborted request. Providers kick you with
    a 509 or a stall; the path that recovers in 200 ms costs no reserve, the one that takes 8 s costs the stream.

Two things it deliberately does not do: it never opens a second connection on a line that has a stream on it
(it probes the provider's panel, not its stream), and it never switches a provider whose stream is live (the hub
asks once at tune time and the engine keeps that address for its whole life).
"""

import json
import logging
import threading
import time

log = logging.getLogger("coax.egress")

# "direct" is always available, always the fallback, and never wins a measurement on numbers alone.
DIRECT = "direct"
KINDS = ("direct", "gluetun", "warp")

# Weights of the composite score. They sum to 1.0 and are surfaced in the UI so the ranking is explainable.
WEIGHTS = {"consistency": 0.45, "first_byte": 0.25, "headroom": 0.20, "recovery": 0.10}
# A provider is only moved off its endpoint for a real difference: the noise floor of a handful of requests.
SWITCH_MARGIN = 0.12
# Strikes and cooldown, the Smart Standby shape: one failure never decides, and the wait doubles.
MAX_STRIKES = 3
COOLDOWN_START = 60.0
COOLDOWN_MAX = 3600.0

# The probe: a paced series of small requests (like segment arrival), then a burst, then one abort.
PROBE_REQUESTS = 6
PROBE_SPACING = 0.35          # seconds between the paced requests: a compressed version of a segment cadence
PROBE_BURST_BYTES = 2 * 1024 * 1024
PROBE_TIMEOUT = (6, 20)
# A stream needs about this much for 1080p; used only when the provider's own bitrate is unknown.
ASSUMED_BITRATE_MBPS = 6.0
# Jitter is scored in absolute milliseconds: steady up to the floor, no credit past the ceiling. A path that
# varies by 50 ms or more between segment fetches will lose its place against a provider publishing in real time.
JITTER_FLOOR_MS = 5.0
JITTER_FULL_MS = 50.0


def default_settings():
    """The `egress` block. Off by default, so an upgrade changes no behavior until it is switched on."""
    return {
        "enabled": False,
        "mode": "auto",            # auto: measure and pick per provider. fixed: keep `assignments` as set.
        "endpoints": [],           # [{id, kind, name, socks, enabled, strikes, cooldown_until}]
        "assignments": {},         # {provider_id: endpoint_id}  ("direct" allowed, absent = auto)
        "scores": {},              # {provider_id: {endpoint_id: {...detail, score}}}
        "checks": {},              # {endpoint_id: {vpn, public_ip}} or {endpoint_id: {error}}
        "interval_minutes": 30,
        "last_run": 0.0,
        "last_error": "",
    }


def default_endpoint():
    """One endpoint.

    socks:       the SOCKS5 listener coax sends provider traffic through (127.0.0.1:1080 for Gluetun's built-in
                 proxy, 127.0.0.1:1081 for the WARP container).
    control_url: Gluetun's HTTP control server (docker-compose.vpn.yml publishes 127.0.0.1:8001:8000). Optional:
                 with it, coax can read the VPN status and the public IP, which is how "test" proves the tunnel
                 is really carrying traffic. Without it coax still measures the SOCKS path itself.
    country/city/servers: what this container was told to connect to (SERVER_COUNTRIES, SERVER_CITIES,
                 SERVER_HOSTNAMES). Gluetun has no API to change these at runtime, so they are shown here as the
                 endpoint's label and checked against the container; empty means Gluetun's own auto choice.
    license_key: WARP+ license, for the WARP container (WARP_LICENSE_KEY).
    """
    return {
        "id": "", "kind": "gluetun", "name": "", "socks": "", "enabled": True,
        "control_url": "", "api_key": "",
        "country": "", "city": "", "servers": "", "license_key": "",
        "strikes": 0, "cooldown_until": 0.0,
    }


def validate_endpoint(endpoint):
    """A precise, user-facing problem with one endpoint, or None."""
    kind = endpoint.get("kind")
    if kind not in KINDS:
        return "kind must be one of %s" % ", ".join(KINDS)
    socks = str(endpoint.get("socks") or "").strip()
    if not socks:
        return "a SOCKS address is required, for example 127.0.0.1:1080"
    host, _, port = socks.rpartition(":")
    if not host or not port.isdigit() or not (0 < int(port) < 65536):
        return "the SOCKS address must be host:port, for example 127.0.0.1:1080"
    if kind in ("gluetun", "warp") and host not in ("127.0.0.1", "localhost"):
        return ("a %s endpoint is a sidecar container on this machine, so its SOCKS address must be on the "
                "loopback, 127.0.0.1:port (not %s)" % (kind, host))
    control = str(endpoint.get("control_url") or "").strip()
    if control and not control.startswith(("http://", "https://")):
        return "the control URL must start with http:// or https:// (for example http://127.0.0.1:8001)"
    return None


class PathError(Exception):
    """An endpoint could not complete the probe."""


def probe_control(endpoint):
    """Ask a Gluetun control server what it is doing. Returns a dict, or raises PathError.

    Two reads: `/v1/vpn/status` proves the tunnel is up, and `/v1/publicip/ip` proves traffic really leaves from
    an address of its own. That is the difference between "the container is running" and "the VPN works", which
    is exactly what a credential test has to answer.
    """
    import requests

    base = str(endpoint.get("control_url") or "").strip().rstrip("/")
    if not base:
        raise PathError("no control URL: add Gluetun's control server address to test its credits and status")
    headers = {}
    key = str(endpoint.get("api_key") or "").strip()
    if key:
        headers["X-API-Key"] = key
    out = {}
    for path, name in (("/v1/vpn/status", "vpn"), ("/v1/publicip/ip", "public_ip")):
        try:
            resp = requests.get(base + path, headers=headers, timeout=(4, 10))
        except requests.RequestException as exc:
            raise PathError("the control server did not answer at %s (%s)" % (base, _explain(exc))) from exc
        if resp.status_code in (401, 403):
            raise PathError("the control server refused the API key (HTTP %d)" % resp.status_code)
        if resp.status_code >= 400:
            raise PathError("the control server answered HTTP %d for %s" % (resp.status_code, path))
        try:
            out[name] = resp.json()
        except ValueError:
            out[name] = {"raw": resp.text[:200]}
    status = (out.get("vpn") or {}).get("status")
    if status and status != "running":
        raise PathError("the tunnel is %s, not running yet" % status)
    return {"vpn": out.get("vpn"), "public_ip": (out.get("public_ip") or {}).get("public_ip")}



def proxies_of(socks):
    """requests proxies for one SOCKS5 listener; DNS resolves at the proxy, never locally."""
    if not socks:
        return None
    return {"http": "socks5h://%s" % socks, "https": "socks5h://%s" % socks}


def endpoints_by_id(settings):
    return {e.get("id"): e for e in (settings or {}).get("endpoints") or [] if e.get("id")}


def endpoint_for(settings, provider_id):
    """The endpoint id one provider should use now, and its SOCKS address (None means direct).

    Order: fixed assignment, else the best scored endpoint for that provider, else direct. A cooling-down or
    disabled endpoint falls back to direct rather than to another provider's choice, so a failure never silently
    moves a provider onto a path it was not measured on.
    """
    if not settings or not settings.get("enabled"):
        return DIRECT, None
    assigned = (settings.get("assignments") or {}).get(provider_id)
    chosen = assigned
    if settings.get("mode") == "auto":
        chosen = _best_for(settings, provider_id) or assigned or DIRECT
    if chosen == DIRECT:
        return DIRECT, None
    endpoint = endpoints_by_id(settings).get(chosen)
    if endpoint is None or not endpoint.get("enabled", True):
        return DIRECT, None
    if endpoint.get("cooldown_until", 0) > time.time():
        return DIRECT, None
    return chosen, endpoint.get("socks") or None


def _best_for(settings, provider_id):
    """The highest-scoring reachable endpoint for this provider, or None."""
    scored = ((settings.get("scores") or {}).get(provider_id) or {})
    found = endpoints_by_id(settings)
    best, best_score = None, None
    for name, detail in scored.items():
        endpoint = found.get(name)
        if endpoint is None or not endpoint.get("enabled", True):
            continue
        if endpoint.get("cooldown_until", 0) > time.time():
            continue
        score = (detail or {}).get("score")
        if score is None:
            continue
        if best_score is None or score < best_score:
            best, best_score = name, score
    return best


def _session(socks):
    import requests

    session = requests.Session()
    proxies = proxies_of(socks)
    if proxies:
        session.proxies.update(proxies)
    return session


def measure(socks, url, bitrate_mbps=None, user_agent=None):
    """Probe one (provider, endpoint) path and return its detail dict, `score` included (lower is better).

    The four parts are normalized to 0..1 (1 is best) before weighting, so the UI can show both the raw numbers
    and why the ranking came out as it did.
    """
    import statistics

    from app import USER_AGENT

    ua = user_agent or USER_AGENT
    need = float(bitrate_mbps or ASSUMED_BITRATE_MBPS)
    session = _session(socks)
    fetches = []
    try:
        # 1. Paced small requests: the consistency signal. Spacing mimics a segment cadence, so a path that
        #    stutters under repeated use shows it here rather than in a single lucky request.
        for index in range(PROBE_REQUESTS):
            if index:
                time.sleep(PROBE_SPACING)
            started = time.monotonic()
            resp = session.get(url, timeout=PROBE_TIMEOUT, stream=True, headers={"User-Agent": ua})
            first = time.monotonic() - started
            resp.close()
            fetches.append({"ttfb": first, "status": resp.status_code})

        ttfb = [f["ttfb"] for f in fetches]
        # 2. One burst read: can the path fill coax's reserve at all, and how fast.
        started = time.monotonic()
        resp = session.get(url, timeout=PROBE_TIMEOUT, stream=True, headers={"User-Agent": ua})
        read = 0
        for chunk in resp.iter_content(64 * 1024):
            read += len(chunk)
            if read >= PROBE_BURST_BYTES:
                break
        burst_seconds = max(time.monotonic() - started, 0.001)
        resp.close()
        mbps = (read / burst_seconds / 1024.0 / 1024.0) * 8.0

        # 3. Recovery: abort one request mid-flight, then see how fast the next answer arrives. A path that
        #    hesitates here is the one that drains the reserve after a provider hiccup.
        try:
            broken = session.get(url, timeout=PROBE_TIMEOUT, stream=True, headers={"User-Agent": ua})
            iterator = broken.iter_content(1024)
            next(iterator, None)
            broken.close()
        except Exception:  # noqa: BLE001 - the abort is the point; the timing below is what matters
            pass
        started = time.monotonic()
        resp = session.get(url, timeout=PROBE_TIMEOUT, stream=True, headers={"User-Agent": ua})
        recovery = time.monotonic() - started
        resp.close()
    except Exception as exc:  # noqa: BLE001 - the caller turns this into a strike
        raise PathError(_explain(exc)) from exc
    finally:
        session.close()

    median_ttfb = statistics.median(ttfb)
    # The first request on a path pays DNS, TCP and TLS once; every path pays it once, and it is what a viewer
    # waits for at a tune, so it is the first-byte sample. Consistency is a steady-state property, so jitter is
    # taken over the warm requests only.
    warm = ttfb[1:] if len(ttfb) > 2 else ttfb
    jitter_seconds = statistics.pstdev(warm) if len(warm) > 1 else 0.0
    jitter_ms = 1000.0 * jitter_seconds
    # Jitter is judged in absolute milliseconds, never as a percentage: a path answering in 1 ms has a huge
    # relative spread and is still perfectly steady (a percentage made a fast local path look worse than a 200 ms
    # one). What stalls a stream is jitter approaching the time a segment takes to fetch, so the scale is absolute.
    consistency = max(0.0, min(1.0, 1.0 - ((jitter_ms - JITTER_FLOOR_MS) / (JITTER_FULL_MS - JITTER_FLOOR_MS))))
    first_byte = max(0.0, min(1.0, 1.0 - (median_ttfb / 1.5)))          # 1.5 s to first byte scores zero
    headroom = max(0.0, min(1.0, (mbps / need) / 3.0))                    # 3x the stream's bitrate is full marks
    recovery_part = max(0.0, min(1.0, 1.0 - (recovery / 2.0)))            # 2 s to recover scores zero
    score = (WEIGHTS["consistency"] * (1.0 - consistency)
             + WEIGHTS["first_byte"] * (1.0 - first_byte)
             + WEIGHTS["headroom"] * (1.0 - headroom)
             + WEIGHTS["recovery"] * (1.0 - recovery_part))
    return {
        "score": round(score, 4),
        "parts": {"consistency": round(consistency, 3), "first_byte": round(first_byte, 3),
                  "headroom": round(headroom, 3), "recovery": round(recovery_part, 3)},
        "ttfb_ms": round(1000.0 * median_ttfb),
        "jitter_ms": round(jitter_ms),
        "mbps": round(mbps, 1),
        "needed_mbps": round(need, 1),
        "recovery_ms": round(1000.0 * recovery),
        "requests": len(fetches),
    }


def _explain(exc):
    name = type(exc).__name__
    text = str(exc)
    if "Missing dependencies for SOCKS" in text or name == "InvalidSchema":
        return "this build has no SOCKS support"
    if name in ("ProxyError", "ConnectTimeout", "ConnectionError"):
        return "the sidecar did not answer on its SOCKS address"
    return "%s: %s" % (name, text[:160])


def test_endpoint(endpoint, providers=None):
    """Test one endpoint on its own: its control server (credentials, tunnel state, exit IP) and, for each
    provider, whether that path actually works against that provider's own address.

    This is the per-endpoint counterpart of a round: the user pressed Test on one row and wants the answer for
    that row, including a provider that is slow through it and fast through another.
    """
    out = {"endpoint": endpoint.get("id"), "name": endpoint.get("name") or endpoint.get("id")}
    try:
        out.update(probe_control(endpoint))
    except PathError as exc:
        if endpoint.get("control_url"):
            out["error"] = str(exc)
        else:
            out["note"] = str(exc)
    if out.get("error"):
        return out                     # a tunnel that is not running cannot be measured honestly
    out["providers"] = {}
    for provider in (providers or []):
        url = _probe_url(provider)
        if not url:
            out["providers"][provider.get("id")] = {"error": "no panel or M3U address to probe"}
            continue
        try:
            out["providers"][provider.get("id")] = measure(
                endpoint.get("socks"), url, user_agent=provider.get("user_agent") or None)
        except PathError as exc:
            out["providers"][provider.get("id")] = {"error": str(exc)}
    return out


class Prober:
    """Measures every (provider, endpoint) pair, one at a time, and keeps each provider on its best path.

    Sequential by design: only one endpoint is ever exercised at once, so no measurement can compete with a
    stream for a provider line, and no provider is ever reached from two addresses in the same moment.
    """

    def __init__(self, store, hub=None):
        self.store = store
        self.hub = hub
        self._lock = threading.Lock()
        self._thread = None
        self._stop = threading.Event()
        self.report = {}

    # -- one round ---------------------------------------------------------------------------------------
    def run_once(self, provider_ids=None):
        if not self._lock.acquire(timeout=0):
            return {"skipped": "a measurement is already running"}
        try:
            return self._round(provider_ids)
        finally:
            self._lock.release()

    def _round(self, provider_ids=None):
        cfg = self.store.get()
        settings = _merged(cfg.get("egress"))
        if not settings.get("enabled"):
            return {"skipped": "egress is switched off"}
        endpoints = [e for e in settings["endpoints"] if e.get("enabled", True)]
        if not endpoints:
            _save(self.store, settings, "add at least one endpoint (Gluetun or WARP) first")
            return {"skipped": "no endpoints"}
        providers = [p for p in cfg.get("providers") or [] if p.get("enabled", True)]
        if provider_ids:
            providers = [p for p in providers if p.get("id") in provider_ids]
        if not providers:
            _save(self.store, settings, "no enabled provider to measure")
            return {"skipped": "no providers"}

        # Credentials and tunnel state first, once per endpoint (not once per provider): a Gluetun control server
        # answers for the whole container, and the answer is what tells a bad key from a slow path.
        checks = {}
        for endpoint in endpoints:
            try:
                checks[endpoint["id"]] = probe_control(endpoint)
            except PathError as exc:
                checks[endpoint["id"]] = {"error": str(exc)} if endpoint.get("control_url") else {"note": str(exc)}

        report = {}
        for provider in providers:
            pid = provider.get("id")
            url = _probe_url(provider)
            if not url:
                report[pid] = {"error": "this provider has no panel or M3U address to probe"}
                continue
            row = settings["scores"].setdefault(pid, {})
            for endpoint in endpoints:
                if endpoint.get("cooldown_until", 0) > time.time():
                    row[endpoint["id"]] = {"error": "cooling down", "score": None}
                    continue
                try:
                    detail = measure(endpoint.get("socks"), url,
                                     bitrate_mbps=_bitrate(cfg, pid, self.hub),
                                     user_agent=provider.get("user_agent") or None)
                except PathError as exc:
                    endpoint["strikes"] = int(endpoint.get("strikes") or 0) + 1
                    if endpoint["strikes"] >= MAX_STRIKES:
                        endpoint["cooldown_until"] = time.time() + min(
                            COOLDOWN_MAX, COOLDOWN_START * (2 ** (endpoint["strikes"] - MAX_STRIKES)))
                        endpoint["strikes"] = 0
                    row[endpoint["id"]] = {"error": str(exc), "score": None}
                    log.warning("egress %s for provider %s: %s", endpoint["id"], pid, exc)
                    continue
                endpoint["strikes"] = 0
                endpoint["cooldown_until"] = 0.0
                row[endpoint["id"]] = detail
                report.setdefault(pid, {})[endpoint["id"]] = detail
                log.info("egress %s for provider %s scored %.3f (ttfb %d ms, jitter %d ms, %.1f Mbit/s, "
                         "recovery %d ms)", endpoint["id"], pid, detail["score"], detail["ttfb_ms"],
                         detail["jitter_ms"], detail["mbps"], detail["recovery_ms"])

        # A provider with no reachable endpoint at all is recorded honestly, and its traffic stays direct.
        for provider in providers:
            pid = provider.get("id")
            best = _best_for(settings, pid)
            previous = (settings.get("assignments") or {}).get(pid)
            if settings.get("mode") == "auto":
                if best:
                    if previous != best and _worth_switching(settings, pid, previous, best):
                        settings["assignments"][pid] = best
                        log.info("egress: provider %s %s -> %s", pid, previous or "auto", best)
                elif previous and previous != DIRECT:
                    remaining = ((settings.get("scores") or {}).get(pid) or {}).get(previous) or {}
                    if remaining.get("score") is None:
                        log.warning("egress: provider %s has no reachable endpoint; using direct until one "
                                    "answers", pid)
        settings["last_run"] = time.time()
        settings["last_error"] = ""
        settings["checks"] = checks
        _save(self.store, settings)
        self.report = dict(report, _checks=checks)
        return report

    # -- the timer ---------------------------------------------------------------------------------------
    def start(self):
        if self._thread and self._thread.is_alive():
            return self._thread
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="coax-egress", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self):
        self._stop.set()

    def _loop(self):
        while True:
            settings = _merged(self.store.get().get("egress"))
            interval = max(5.0, float(settings.get("interval_minutes") or 30)) * 60.0
            if self._stop.wait(interval):
                return
            try:
                if (self.store.get().get("egress") or {}).get("enabled"):
                    self.run_once()
            except Exception:  # noqa: BLE001 - the prober never takes coax down
                log.exception("egress: measurement round failed")


def _worth_switching(settings, provider_id, previous, best):
    """Hysteresis, so a noisy reading never flaps a provider's address."""
    if not previous or previous == DIRECT:
        return True
    scored = (settings.get("scores") or {}).get(provider_id) or {}
    current = (scored.get(previous) or {}).get("score")
    candidate = (scored.get(best) or {}).get("score")
    if candidate is None:
        return False
    if current is None:
        return True
    return candidate < current * (1.0 - SWITCH_MARGIN)


def _merged(block):
    merged = default_settings()
    if isinstance(block, dict):
        merged.update(block)
    return merged


def _save(store, settings, error=None):
    if error is not None:
        settings["last_error"] = error

    def mutate(cfg):
        cfg["egress"] = settings

    try:
        store.update(mutate)
    except Exception:  # noqa: BLE001 - a failed save must never kill the prober
        log.exception("egress: could not save the measurement result")


def _probe_url(provider):
    """The address that decides whether that provider's streams will play: its panel, else its M3U."""
    server = (provider.get("server") or "").strip()
    if server:
        if not server.startswith(("http://", "https://")):
            server = "http://" + server
        return server.rstrip("/") + "/"
    m3u = (provider.get("m3u_url") or "").strip()
    if m3u:
        return m3u
    return ""


def _bitrate(cfg, provider_id, hub=None):
    """The provider's own stream bitrate when coax has one, so headroom means "enough for this provider".

    The live hub knows the bitrate of every playing stream (`Hub.status()`); without a hub (a manual run from a
    test) the probe falls back to the assumed bitrate. Never guesses from a stopped stream.
    """
    if hub is None:
        return None
    try:
        for session in hub.status() or []:
            if session.get("provider_id") != provider_id:
                continue
            bps = session.get("bitrate_bps") or 0
            if bps > 0:
                return bps / 1_000_000.0
    except Exception:  # noqa: BLE001 - the probe must run without a hub
        return None
    return None



_prober = None
_prober_lock = threading.Lock()


def prober(store, hub=None):
    """The process-wide prober (main.py starts its timer; the API reuses it for a manual run)."""
    global _prober
    with _prober_lock:
        if _prober is None or _prober.store is not store:
            _prober = Prober(store, hub)
        elif hub is not None:
            _prober.hub = hub
        return _prober
