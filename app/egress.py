"""Egress: which VPN path each provider's traffic leaves by.

An endpoint is a SOCKS5 listener coax reaches privately, by container name on a shared Docker network or on the
loopback when coax runs on the host: Gluetun's own proxy (one Gluetun container per VPN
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
consistency, not speed, and above all by whether the provider's own video arrives fast enough:

  - video (70%): real segments of one of the provider's channels, timed against their length through the path. The
    panel and the video CDN are different hosts, so this is the one part that sees what playback sees.
  - consistency (13.5%): how evenly a series of small requests completes. HLS segments arrive on a cadence; a path
    whose fetch times swing wildly will drop behind the playlist even though each request "worked".
  - first byte (7.5%): time to first byte dominates tune latency, and its first-request cost (DNS, TLS, CDN cold
    start) is measured separately because that is what the viewer waits for at a tune.
  - headroom (6%): a burst read against the provider's own stream bitrate, so "enough for this provider" is
    judged, not "as much as possible".
  - recovery (3%): how quickly the path answers after one deliberately aborted request. Providers kick you with
    a 509 or a stall; the path that recovers in 200 ms costs no reserve, the one that takes 8 s costs the stream.

Two things it deliberately does not do: it never opens a second connection on a line that has a stream on it
(the video sample holds an idle line like an on-demand play, and a tune takes it back at once), and it never
switches a provider whose stream is live (the hub asks once at tune time and the engine keeps that address for its
whole life).
"""

import copy
import logging
import re
import threading
import time

log = logging.getLogger("coax.egress")

# A probe URL carries the provider's login, and requests puts the URL into its exception text. Both fields are
# masked, because the repo's redact() only covers `password=` and a username is a working half of a login.
_LOGIN_IN_URL = re.compile(r"((?:username|password)=)[^&\s'\"]*", re.IGNORECASE)


def mask_login(text):
    return _LOGIN_IN_URL.sub(r"\1********", str(text))

# "direct" is always available, always the fallback, and never wins a measurement on numbers alone.
DIRECT = "direct"
KINDS = ("direct", "gluetun", "warp")

# Weights of the composite score. They sum to 1.0 and are surfaced in the UI so the ranking is explainable.
# `stream` is the speed of real video segments from the provider's CDN, which is a different host from the panel the
# other four parts time: measured in production, the path with the best panel score (0.27) fetched TPS's 4-second
# segments at 0.2x to 0.8x real time and starved the stream, while direct and WARP fetched them at 6x to 22x. So the
# stream part carries the most weight, and the other four keep their old proportions between them.
# The video decides: the provider's CDN is what a viewer's stream is fetched from, so its speed through a path is 70%
# of the score, and the panel's own timings (the other four parts, in their old proportions) only separate paths whose
# video is alike. Without a video sample the panel parts are all there is and are re-weighted to the whole.
WEIGHTS = {"stream": 0.70, "consistency": 0.135, "first_byte": 0.075, "headroom": 0.06, "recovery": 0.03}
# Video segments: two recent ones are timed (the slower counts, because one stall is what drains a reserve), each
# against its own duration. Full marks at 4x real time; at or below 1x a path cannot keep a stream fed at all.
STREAM_SEGMENTS = 2
STREAM_FULL_RATIO = 4.0
# Below this a path is not allowed to win, whatever its other parts say: segments arriving barely faster than they
# play leave no room for a provider's own hiccups. Its score is floored at STREAM_SLOW_FLOOR.
STREAM_MIN_RATIO = 1.5
STREAM_SLOW_FLOOR = 0.9
# How much better an endpoint's video part (0..1, full at STREAM_FULL_RATIO) must be than direct's before a provider
# leaves direct for it: 0.1 is 0.3x real time, above the round-to-round noise of a segment timing.
STREAM_VIDEO_MARGIN = 0.1
# One segment may take at most this long, so a starved path is measured as starved rather than waited on.
STREAM_SEGMENT_BUDGET = 12.0
# Connect and per-read timeouts while a provider line is borrowed. A tune that needs the line waits VOD_STOP_WAIT
# (8 s) for it; the cut only reaches a response that has started, so a request still waiting for its headers must
# give up well inside that wait on its own.
STREAM_TIMEOUT = (3, 4)
# A provider is only moved off its endpoint for a real difference: the noise floor of a handful of requests.
SWITCH_MARGIN = 0.12
# Measured against live panels, one round of a path varied by up to 4x (0.136 to 0.552 for the same pair), so a
# single reading decides nothing here. Each pair keeps its recent scores and is judged on the median of them,
# which is why a provider's path only changes once the evidence is there rather than on one unlucky sample.
SCORE_HISTORY = 5
# Strikes and cooldown, the Smart Standby shape: one failure never decides, and the wait doubles.
MAX_STRIKES = 3
COOLDOWN_START = 60.0
COOLDOWN_MAX = 3600.0

# The probe: a paced series of small requests (like segment arrival), then a burst, then one abort.
PROBE_REQUESTS = 6
PROBE_SPACING = 0.35          # seconds between the paced requests: a compressed version of a segment cadence
PROBE_BURST_BYTES = 8 * 1024 * 1024
# ...and no longer than this, so a genuinely slow path is measured rather than waited on for a minute.
PROBE_BURST_SECONDS = 4.0
# The head of a download is not the path's speed: DNS, TCP, TLS and slow start are all in it, and they dominate a
# short read. Measured against a live panel, a 2 MiB read reported 3.1 Mbit/s where a sustained read of the same
# URL gave about 1980 Mbit/s, because the transfer was over before it left slow start. Those bytes are read and
# discarded - by count, or by time on a slow path that would otherwise never reach the count.
PROBE_WARMUP_BYTES = 128 * 1024
PROBE_WARMUP_SECONDS = 0.5
# The whole burst, warm-up and first body byte included, ends by this many seconds after the answer's headers. The
# loop's own deadline is only checked when a chunk arrives, and a panel trickling a few bytes per read never trips the
# read timeout, so without a wall-clock stop one probe could hold the round (and its lock) for minutes.
PROBE_BURST_BUDGET = PROBE_WARMUP_SECONDS + PROBE_BURST_SECONDS + 3.0
# Below this many timed bytes, a body is a login page, an error, or a playlist too short to say anything about
# sustained speed: the timing granularity dominates and the figure comes out absurd (a 200 KiB body reported
# 562 Mbit/s on loopback because it arrived in a single chunk). Headroom is then left unknown, and left out of the
# score, rather than scored on a measurement that means nothing.
MIN_BURST_BYTES = 1024 * 1024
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
        "assignments": {},         # {provider_id: endpoint_id}  the user's own choices; never written by a round
        "automatic": {},           # {provider_id: endpoint_id}  what the last automatic round picked
        "default_endpoint": "",    # endpoint every provider without its own assignment uses ("" = direct)
        "scores": {},              # {provider_id: {endpoint_id: {...detail, score}}}
        "checks": {},              # {endpoint_id: {vpn, public_ip, exit}} or {endpoint_id: {error}}
        "panels": {},              # {provider_id: {host, ip, city, region, country, org, anycast}}
        # Every 6 hours. A round reaches each provider's panel from every exit in turn, which a panel can read as
        # an account shared between addresses; rarely, and only while idle (a provider on air is reached by its
        # own route alone), is what keeps that from looking like sharing.
        "interval_minutes": 360,
        "last_run": 0.0,
        "last_error": "",
    }


def default_endpoint():
    """One endpoint.

    socks:       the SOCKS5 listener coax sends provider traffic through (gluetun-a:1080 by container name on a
                 shared Docker network, or 127.0.0.1:1080 when coax runs on the host).
    control_url: Gluetun's HTTP control server (http://gluetun-a:8000, or http://127.0.0.1:8000 from inside its
                 network). Optional: with it, coax can read the VPN status and the public IP, which is how "test"
                 proves the tunnel is really carrying traffic. Without it coax still measures the SOCKS path itself.
    country/city/servers: where this container should connect. The environment sets the starting point
                 (SERVER_COUNTRIES, SERVER_CITIES, SERVER_HOSTNAMES) and **Apply location now** changes it at
                 runtime through the control server; empty means Gluetun's own auto choice.
    license_key: WARP+ license, for the WARP container (WARP_LICENSE_KEY).
    """
    return {
        "id": "", "kind": "gluetun", "name": "", "socks": "", "enabled": True,
        "control_url": "", "api_key": "",
        "vpn_provider": "", "country": "", "city": "", "servers": "", "license_key": "",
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
    if not host or len(port) > 5 or not port.isascii() or not port.isdecimal() or not (0 < int(port) < 65536):
        return "the SOCKS address must be host:port, for example 127.0.0.1:1080"
    # A sidecar endpoint is reached on the loopback when coax runs on the host, or by container name when coax runs
    # in Docker. Anything else would be a proxy on another machine, which is a different trust decision, so it is
    # refused rather than silently allowed to become an open relay.
    if kind in ("gluetun", "warp") and not _local_sidecar_host(host):
        return ("a %s endpoint must be a sidecar coax can reach privately: 127.0.0.1:port when coax runs on the "
                "host, or a container name such as gluetun-a:1080 when it runs in Docker (not %s)" % (kind, host))
    control = str(endpoint.get("control_url") or "").strip()
    if control:
        import urllib.parse

        if not control.startswith(("http://", "https://")):
            return "the control URL must start with http:// or https:// (for example http://127.0.0.1:8000)"
        parsed = urllib.parse.urlsplit(control)
        # The control server gets the stored API key and its answers are shown on the page, so it is held to the same
        # rule as the SOCKS address: a sidecar, never an arbitrary host. coax appends its own paths, so a query or a
        # fragment (which would swallow them) or embedded credentials are refused too.
        if parsed.query or parsed.fragment or parsed.username or parsed.password or "?" in control:
            return "the control URL is the server's address only, for example http://gluetun-a:8000"
        if not parsed.hostname or not _local_sidecar_host(parsed.hostname):
            return ("the control URL must be a sidecar coax can reach privately: http://127.0.0.1:port or a "
                    "container name such as http://gluetun-a:8000 (not %s)" % (parsed.hostname or control))
    return None


def _local_sidecar_host(host):
    """True for a loopback address or a plain container name, false for anything routable elsewhere."""
    host = host.strip().lower()
    if host in ("127.0.0.1", "localhost", "::1"):
        return True
    if "." in host or ":" in host:
        return False        # an IP address or a dotted name: somewhere else on the network
    return bool(host) and all(c.isalnum() or c in "-_" for c in host)   # a docker service name


class PathError(Exception):
    """An endpoint could not complete the probe.

    `no_strike` marks a failure the path is not to blame for. An HTTP error proves the path works and that the
    provider (or the login) is what refused, so punishing the endpoint for it would push every endpoint into
    cooldown the moment a provider changes its panel or a password goes stale.
    """

    def __init__(self, message, no_strike=False):
        super().__init__(message)
        self.no_strike = no_strike


# Gluetun's control server answers these; a write only ever changes locations, never credentials.
CONTROL_VPN_SETTINGS = "/v1/vpn/settings"
CONTROL_VPN_STATUS = "/v1/vpn/status"
CONTROL_PUBLIC_IP = "/v1/publicip/ip"
# WARP has no status API, so Cloudflare's own trace is the only honest test of its tunnel.
WARP_TRACE_URL = "https://cloudflare.com/cdn-cgi/trace"


def _control_headers(endpoint):
    headers = {}
    key = str(endpoint.get("api_key") or "").strip()
    if key:
        headers["X-API-Key"] = key
    return headers


def _control_base(endpoint):
    base = str(endpoint.get("control_url") or "").strip().rstrip("/")
    if not base:
        raise PathError("no control URL: add Gluetun's control server address (it publishes 8000/tcp)")
    return base


def _control_get(endpoint, path, timeout=(4, 10)):
    """One read from Gluetun's control server, with its refusals translated into plain sentences."""
    import requests

    base = _control_base(endpoint)
    try:
        resp = requests.get(base + path, headers=_control_headers(endpoint), timeout=timeout)
    except requests.RequestException as exc:
        raise PathError("the control server did not answer at %s (%s)" % (base, _explain(exc))) from exc
    if resp.status_code in (401, 403):
        # A stale key says nothing about the tunnel: the SOCKS path is still measured and never cooled down for it.
        raise PathError("the control server refused the API key (HTTP %d)" % resp.status_code, no_strike=True)
    if resp.status_code >= 400:
        raise PathError("the control server answered HTTP %d for %s" % (resp.status_code, path))
    try:
        return resp.json()
    except ValueError:
        return {"raw": resp.text[:200]}


def probe_control(endpoint):
    """Ask a Gluetun control server what it is doing. Returns a dict, or raises PathError.

    Two reads: `/v1/vpn/status` proves the tunnel is up, and `/v1/publicip/ip` proves traffic really leaves from
    an address of its own. That is the difference between "the container is running" and "the VPN works", which
    is exactly what a credential test has to answer.
    """
    if not str(endpoint.get("control_url") or "").strip():
        # Still measurable over SOCKS: this only means the tunnel's own status cannot be read.
        raise PathError("no control URL, so the tunnel status is unknown; the path itself is measured below",
                        no_strike=True)
    status_doc = _control_get(endpoint, CONTROL_VPN_STATUS)
    ip_doc = _control_get(endpoint, CONTROL_PUBLIC_IP)
    status = (status_doc or {}).get("status")
    if status and status != "running":
        raise PathError("the tunnel is %s, not running yet" % status)
    ip_doc = ip_doc if isinstance(ip_doc, dict) else {}
    out = {"vpn": status_doc, "public_ip": ip_doc.get("public_ip"),
           # Gluetun's own look-up of its exit, kept as the fallback when the exit cannot be located directly.
           "gluetun": {"status": status or "unknown", "public_ip": ip_doc.get("public_ip"),
                       "city": ip_doc.get("city") or None, "region": ip_doc.get("region") or None,
                       "country": ip_doc.get("country") or None, "org": ip_doc.get("organization") or None}}
    try:
        out["gluetun"].update(_gluetun_settings(endpoint))
    except PathError as exc:
        out["gluetun"]["settings_error"] = str(exc)
    return out


def _gluetun_settings(endpoint):
    """What the container says it is: its VPN provider, tunnel type and the server selection it is running."""
    doc = _control_get(endpoint, CONTROL_VPN_SETTINGS)
    doc = doc if isinstance(doc, dict) else {}
    provider_block = doc.get("provider") if isinstance(doc.get("provider"), dict) else {}
    selection = provider_block.get("server_selection")
    selection = selection if isinstance(selection, dict) else {}
    return {"provider": provider_block.get("name") or None, "vpn_type": doc.get("type") or None,
            "connected_to": {"countries": selection.get("countries") or [],
                             "cities": selection.get("cities") or [],
                             "hostnames": selection.get("hostnames") or []}}


def location_of(endpoint):
    """The location fields one endpoint carries, as the lists Gluetun's API expects."""
    def split(value):
        text = str(value or "").strip()
        if not text:
            return []
        return [part.strip() for part in text.split(",") if part.strip()]

    return {"countries": split(endpoint.get("country")),
            "cities": split(endpoint.get("city")),
            "hostnames": split(endpoint.get("servers"))}


def apply_location(endpoint, current=None):
    """Point a Gluetun endpoint at a new country/city/server, over its control server, with no restart.

    `PUT /v1/vpn/settings` merges what is sent over what is running, and an explicitly empty list CLEARS a filter
    while an omitted key leaves it alone (gosettings.OverrideWithSlice). So "Auto" has to send [] and not skip the
    key, or the old country would quietly survive. The VPN type and provider name are repeated from the current
    settings because the merge requires them; the type cannot be empty.

    This is the one place coax writes to a sidecar. It is deliberately limited to server selection: credentials,
    the provider name and the tunnel type are never touched.
    """
    import requests

    base = _control_base(endpoint)
    if current is None:
        current = _control_get(endpoint, CONTROL_VPN_SETTINGS)
    if not isinstance(current, dict):
        current = {}
    vpn_type = str(current.get("type") or "").strip()
    provider_block = current.get("provider")
    provider = str((provider_block or {}).get("name") or "").strip() if isinstance(provider_block, dict) else ""
    if not vpn_type or not provider:
        raise PathError("the control server did not report the VPN type and provider, so it cannot be re-pointed")
    wanted_provider = str(endpoint.get("vpn_provider") or "").strip()
    if wanted_provider and wanted_provider.lower() != provider.lower():
        raise PathError("this endpoint is on %s, not %s: the provider cannot be changed from coax; start a "
                        "container for it instead" % (provider, wanted_provider))
    where = location_of(endpoint)
    body = {"type": vpn_type,
            "provider": {"name": provider,
                         "server_selection": {"vpn": vpn_type, "mode": "random",
                                              "countries": where["countries"],
                                              "cities": where["cities"],
                                              "hostnames": where["hostnames"]}}}
    try:
        resp = requests.put(base + CONTROL_VPN_SETTINGS, headers=_control_headers(endpoint), json=body,
                            timeout=(6, 30))
    except requests.RequestException as exc:
        raise PathError("could not reach the control server to change location (%s)" % _explain(exc)) from exc
    text = (resp.text or "").strip()
    if resp.status_code in (401, 403):
        raise PathError("the control server refused the API key (HTTP %d)" % resp.status_code)
    if resp.status_code >= 400:
        # Gluetun answers 400 with the actual reason, e.g. "the country specified is not valid: ...".
        raise PathError("the control server rejected the change: %s" % (text[:200] or "HTTP %d" % resp.status_code))
    return {"status": text, "location": where}


def probe_warp(endpoint):
    """Prove a WARP sidecar is really on WARP, and read the address it leaves by.

    WARP has no control server, so the only honest answer comes from Cloudflare's own trace through its SOCKS port:
    `warp=on` or `warp=plus` means the tunnel is carrying the traffic, `warp=off` means the container is up but not
    tunnelled. The exit IP is the address the provider will see.
    """
    import requests

    socks = endpoint.get("socks")
    if not socks:
        raise PathError("no SOCKS address to test")
    try:
        resp = requests.get(WARP_TRACE_URL,
                            proxies=proxies_of(socks), timeout=(6, 15),
                            headers={"User-Agent": "coax-egress-test"})
    except Exception as exc:  # noqa: BLE001 - every failure here is "the path does not work"
        raise PathError("the WARP SOCKS address did not answer (%s)" % _explain(exc)) from exc
    if resp.status_code >= 400:
        raise PathError("Cloudflare's trace answered HTTP %d" % resp.status_code)
    fields = {}
    for line in (resp.text or "").splitlines():
        if "=" in line:
            name, _, value = line.partition("=")
            fields[name.strip()] = value.strip()
    state = fields.get("warp") or ""
    out = {"warp": state or "unknown", "public_ip": fields.get("ip"), "location": fields.get("loc"),
           "colo": fields.get("colo")}
    # Only an affirmative state counts: a trace with no warp field, or one this build does not know, is not
    # evidence that the tunnel is carrying traffic.
    if state not in ("on", "plus"):
        detail = "reported warp=%s" % (state or "nothing")
        raise PathError("the WARP container is not tunnelling: %s" % detail)
    return out


def probe_endpoint(endpoint):
    """The honest test for one endpoint, whatever its kind."""
    if endpoint.get("kind") == "warp":
        return probe_warp(endpoint)
    if endpoint.get("kind") == "gluetun":
        return probe_control(endpoint)
    return {"note": "a plain SOCKS endpoint has no status API; only the providers are measured"}





def proxies_of(socks) -> "dict[str, str] | None":
    """requests proxies for one SOCKS5 listener; DNS resolves at the proxy, never locally."""
    if not socks:
        return None
    return {"http": "socks5h://%s" % socks, "https": "socks5h://%s" % socks}


def endpoints_of(settings):
    """The endpoint rows of an egress block, as a list (never None)."""
    rows = (settings or {}).get("endpoints")
    return [e for e in rows if isinstance(e, dict)] if isinstance(rows, list) else []


def endpoints_by_id(settings):
    return {e.get("id"): e for e in (settings or {}).get("endpoints") or [] if e.get("id")}


# Provider types that never leave by an endpoint: FastChannels is an aggregator on the LAN whose /play answers redirect
# to TV Everywhere CDNs that expect the household's own address; an HDHomeRun is a tuner on the LAN. Never measured,
# never routed through a VPN.
DIRECT_ONLY_TYPES = ("fastchannels", "hdhomerun", "dvrhdhr")   # dvrhdhr is Channels DVR on the LAN


def direct_only(provider):
    """True for a provider (dict or type string) that always goes direct."""
    kind = provider.get("type") if isinstance(provider, dict) else provider
    return kind in DIRECT_ONLY_TYPES


def endpoint_for(settings, provider_id, kind=None):
    """The endpoint id one provider should use now, and its SOCKS address (None means direct).

    `kind` is the provider's type: a direct-only type (FastChannels) is direct whatever the settings say.

    Order: the provider's own assignment, else the configured default endpoint (the "all egress" case: one path
    for everything without naming each provider), else in automatic mode the best scored endpoint for that
    provider, else direct. A chosen default wins over automatic picking, because picking one path for everything
    is a decision the user made after measuring; it must not be quietly overruled by the next round.
    """
    if not settings or not settings.get("enabled") or direct_only(kind):
        return DIRECT, None
    assignments = settings.get("assignments") or {}
    # An explicit per-provider choice is honoured in every mode, "direct" included: it is the user saying which
    # address this provider must use, and an automatic round must not quietly overrule it.
    if provider_id in assignments:
        return _usable(settings, assignments[provider_id] or "")
    if settings.get("default_endpoint"):
        return _usable(settings, settings["default_endpoint"])   # one path for everything
    if settings.get("mode") != "auto":
        return DIRECT, None
    # The last path automatic picked, unless a fresher score is available. Reading this rather than the scores
    # fresh is what keeps a provider on one address between rounds and between tunes: a new tune must reuse the
    # route the provider is already on, not re-derive a different one from a noisy reading.
    # A pick that has since been disabled, removed or put in cooldown is no route at all: fall through to the best
    # endpoint still usable rather than sending the provider direct while a measured alternative is there.
    chosen = (settings.get("automatic") or {}).get(provider_id)
    slow = (((settings.get("scores") or {}).get(provider_id) or {}).get(chosen) or {}).get("keeps_up") is False
    if chosen and _endpoint_usable(settings, chosen) and not slow:
        return _usable(settings, chosen)
    best = _best_for(settings, provider_id)
    return _usable(settings, best or "")


def warp_socks(settings):
    """The SOCKS address of the first WARP endpoint that can be used now, or None. Only for the DRM relay's WARP entry
    (app/drmrelay.py): FastChannels itself, and what the hub plays from it, stay direct (direct_only)."""
    return _warp(settings)[1]


def warp_country(settings):
    """The country code (US) that endpoint leaves from, as last measured, or None."""
    check = ((settings or {}).get("checks") or {}).get(_warp(settings)[0]) or {}
    return check.get("location") or (check.get("exit") or {}).get("country")


def _warp(settings):
    if not (settings or {}).get("enabled"):
        return DIRECT, None
    found = (_usable(settings, e.get("id")) for e in endpoints_of(settings) if e.get("kind") == "warp")
    return next((row for row in found if row[1]), (DIRECT, None))


def _usable(settings, endpoint_id):
    """That endpoint's id and SOCKS address, or direct when it is missing, off, or cooling down."""
    if not endpoint_id or endpoint_id == DIRECT:
        return DIRECT, None
    endpoint = endpoints_by_id(settings).get(endpoint_id)
    if endpoint is None or not endpoint.get("enabled", True):
        return DIRECT, None
    if endpoint.get("cooldown_until", 0) > time.time():
        return DIRECT, None
    return endpoint_id, endpoint.get("socks") or None


def _remember(previous, score):
    """Fold one fresh score into the pair's recent history.

    Returns (median, history): `history` is the samples to store on the pair, `median` is what every comparison
    uses, so no caller ever acts on the number one noisy round produced on its own.
    """
    import statistics

    history = []
    if isinstance(previous, dict):
        history = [h for h in (previous.get("history") or []) if isinstance(h, (int, float))]
        if not history and isinstance(previous.get("score"), (int, float)):
            history = [previous["score"]]
    history.append(score)
    history = history[-SCORE_HISTORY:]
    return statistics.median(history), history


def _best_for(settings, provider_id):
    """The path this provider should use: direct, unless a VPN or WARP endpoint is clearly better. None if unknown.

    Direct is measured like every endpoint, and it is the default: an endpoint is only worth its extra hop (and an
    address that is not the household's) when it beats direct by more than the noise margin. With direct unmeasured
    or starving the stream, the best endpoint wins on its own.
    """
    scored = ((settings.get("scores") or {}).get(provider_id) or {})
    direct = scored.get(DIRECT) or {}
    direct_score = direct.get("score") if direct.get("keeps_up") is not False else None
    found = endpoints_by_id(settings)
    best, best_score = None, None
    for name, detail in scored.items():
        if name == DIRECT:
            continue
        endpoint = found.get(name)
        if endpoint is None or not endpoint.get("enabled", True):
            continue
        if endpoint.get("cooldown_until", 0) > time.time():
            continue
        score = (detail or {}).get("score")
        if score is None:
            continue
        if (detail or {}).get("keeps_up") is False:
            continue        # its video arrives too slowly to keep a stream fed: never picked, direct is better
        if best_score is None or score < best_score:
            best, best_score = name, score
    direct_video = (direct.get("parts") or {}).get("stream")
    if direct_score is not None and direct_video is not None:
        # The video decides: with direct's own video measured, an endpoint is only worth it when its video is clearly
        # faster. The panel's timings must not move a provider off direct when direct already feeds the stream
        # well; both at full marks (4x real time or better) means direct.
        best_video = ((scored.get(best) or {}).get("parts") or {}).get("stream") if best else None
        if best_video is None or best_video <= direct_video + STREAM_VIDEO_MARGIN:
            return DIRECT
        return best
    if direct_score is not None and (best_score is None or best_score >= direct_score * (1.0 - SWITCH_MARGIN)):
        return DIRECT
    return best


def _session(socks):
    """A probe session and the proxies every one of its requests must pass.

    The proxies go on each request, not on `session.proxies`: requests ranks an inherited HTTP(S)_PROXY above the
    session's own proxies, so a container with HTTPS_PROXY set would score that proxy under every endpoint's name.
    A request-level entry beats the environment, and an explicit None for direct keeps the environment out too.
    `trust_env` stays on, so REQUESTS_CA_BUNDLE still applies.
    """
    import requests

    return requests.Session(), proxies_of(socks) or {"http": None, "https": None, "all": None}


def measure(socks, url, bitrate_mbps=None, user_agent=None, burst_url=None, cancel=None):
    """Probe one (provider, endpoint) path and return its detail dict, `score` included (lower is better).

    The four parts are normalized to 0..1 (1 is best) before weighting, so the UI can show both the raw numbers
    and why the ranking came out as it did.

    `burst_url` is the body used to judge throughput. When it is missing, or the answer is too small to say
    anything about speed (a login page, an error), headroom is reported as None and left out of the score rather
    than scored zero: a pair of provider errors would otherwise make every path look equally bad on speed.
    """
    import statistics

    from app import USER_AGENT

    ua = user_agent or USER_AGENT
    need = float(bitrate_mbps or ASSUMED_BITRATE_MBPS)
    session, proxies = _session(socks)
    fetches = []
    try:
        # 1. Paced small requests: the consistency signal. Spacing mimics a segment cadence, so a path that
        #    stutters under repeated use shows it here rather than in a single lucky request.
        for index in range(PROBE_REQUESTS):
            if index:
                time.sleep(PROBE_SPACING)
            _check_cancel(cancel)
            started = time.monotonic()
            resp = session.get(url, timeout=PROBE_TIMEOUT, stream=True, headers={"User-Agent": ua},
                               proxies=proxies)
            first = time.monotonic() - started
            code = resp.status_code
            resp.close()
            # A 404 or a 502 is fast on every path; scoring it would rank a broken provider by its error page.
            _require_ok(code)
            fetches.append({"ttfb": first, "status": code})

        ttfb = [f["ttfb"] for f in fetches]
        _check_cancel(cancel)
        # 2. One burst read: can the path fill coax's reserve at all, and how fast. Read from the playlist when
        #    coax has one, because a panel root answers with a 20-byte error that says nothing about speed.
        resp = session.get(burst_url or url, timeout=PROBE_TIMEOUT, stream=True, headers={"User-Agent": ua},
                           proxies=proxies)
        if resp.status_code != 200:
            resp.close()
            _require_ok(resp.status_code)
        # `read` is everything received; only bytes after the warm-up are timed. `warm` is how much was discarded
        # before the clock started, so a body that runs out during warm-up is still recognised as too small to
        # judge rather than reported as a zero-speed path. The warm-up ends on bytes, or on time measured from the
        # first byte of the body: the request's own connect and server think time must not count, or a panel that
        # takes half a second to start answering would leave the warm-up unspent and charge slow start to the path.
        read = warm = 0
        first_byte_at = None
        timed = 0.0
        deadline = float("inf")
        stopped = threading.Event()
        watchdog = threading.Timer(PROBE_BURST_BUDGET, _cut, args=(resp, stopped))
        watchdog.daemon = True
        watchdog.start()
        try:
            for chunk in _chunks(resp, stopped):
                if cancel is not None and cancel.is_set():
                    break
                if not chunk:
                    continue
                now = time.monotonic()
                if first_byte_at is None:
                    first_byte_at = now
                read += len(chunk)
                if not timed:
                    if read <= PROBE_WARMUP_BYTES and now - first_byte_at <= PROBE_WARMUP_SECONDS:
                        warm = read
                        continue
                    timed = now              # the clock starts here, not at the request
                    warm = read              # ...and so do the timed bytes: this chunk arrived over the elapsed
                    deadline = now + PROBE_BURST_SECONDS      # interval, so counting its bytes without its time
                                                              # would report a speed nobody observed
                if read >= PROBE_BURST_BYTES or now >= deadline:
                    break
        finally:
            watchdog.cancel()
            burst_seconds = max(time.monotonic() - timed, 0.001) if timed else 0.0
            resp.close()
        timed_bytes = read - warm
        # Too small to judge: a login page, an error body or an empty playlist is not evidence of a slow path.
        measurable = timed_bytes >= MIN_BURST_BYTES
        mbps = (timed_bytes / burst_seconds / 1024.0 / 1024.0) * 8.0 if measurable else None
        _check_cancel(cancel)

        # 3. Recovery: abort one request mid-flight, then see how fast the next answer arrives. A path that
        #    hesitates here is the one that drains the reserve after a provider hiccup.
        broken = None
        cut = threading.Event()
        try:
            broken = session.get(url, timeout=PROBE_TIMEOUT, stream=True, headers={"User-Agent": ua},
                                 proxies=proxies)
            # The first chunk only, within the burst's own wall-clock budget: a panel trickling bytes would
            # otherwise hold this read (and the round's lock) far past any read timeout.
            watchdog = threading.Timer(PROBE_BURST_BUDGET, _cut, args=(broken, cut))
            watchdog.daemon = True
            watchdog.start()
            try:
                next(broken.iter_content(1024), None)
            finally:
                watchdog.cancel()
        except Exception:  # noqa: BLE001 - the abort is the point; the timing below is what matters
            pass
        finally:
            if broken is not None:
                broken.close()
        _check_cancel(cancel)
        started = time.monotonic()
        resp = session.get(url, timeout=PROBE_TIMEOUT, stream=True, headers={"User-Agent": ua},
                           proxies=proxies)
        recovery = time.monotonic() - started
        resp.close()
        _require_ok(resp.status_code)
    except PathError:
        # Already ours, and it carries `no_strike` when the provider is at fault. Re-wrapping it here would lose
        # that flag and charge the endpoint for an error it did not cause.
        raise
    except Exception as exc:  # noqa: BLE001 - the caller turns this into a strike
        # No `from exc`: the original exception's text holds the probe URL, with the provider's login in it, and
        # a logged traceback would print the whole chain. The message above is the redacted form.
        raise PathError(_explain(exc)) from None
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
    headroom = None if mbps is None else max(0.0, min(1.0, (mbps / need) / 3.0))  # 3x bitrate is full marks
    recovery_part = max(0.0, min(1.0, 1.0 - (recovery / 2.0)))            # 2 s to recover scores zero
    # Weights are re-normalized over the parts that could be measured, so a provider whose panel will not say how
    # fast it is cannot be ranked on a headroom nobody observed.
    parts = {"consistency": round(consistency, 3), "first_byte": round(first_byte, 3),
             "recovery": round(recovery_part, 3)}
    if headroom is not None:
        parts["headroom"] = round(headroom, 3)
    score = _score(parts)
    return {
        "score": round(score, 4),
        "parts": parts,
        "ttfb_ms": round(1000.0 * median_ttfb),
        "jitter_ms": round(jitter_ms),
        "mbps": None if mbps is None else round(mbps, 1),
        "headroom_known": headroom is not None,
        "needed_mbps": round(need, 1),
        "recovery_ms": round(1000.0 * recovery),
        "requests": len(fetches),
    }


class _Probe:
    """One provider being probed: the route it is being reached on now, and a way for a tune to stop it."""

    def __init__(self, provider_id):
        self.provider_id = provider_id
        self.socks = None
        self.cancel = threading.Event()


# Providers being probed right now, so a tune can stop a probe that is reaching the same provider by another exit.
_probes = {}
_probes_lock = threading.Lock()


def _claim(provider_id):
    probe = _Probe(str(provider_id or ""))
    with _probes_lock:
        _probes.setdefault(probe.provider_id, []).append(probe)
    return probe


def _aim(probe, socks):
    """The probe moves to the next endpoint: a cancel meant for the last route does not stop this one."""
    with _probes_lock:
        probe.socks = socks or ""
        probe.cancel.clear()


def _release(probe):
    with _probes_lock:
        rows = _probes.get(probe.provider_id) or []
        if probe in rows:
            rows.remove(probe)
        if not rows:
            _probes.pop(probe.provider_id, None)


def yield_to(provider_id, socks):
    """A stream of this provider is starting on `socks` (None or "" is direct): stop any probe of it on another route.

    The hub calls this at tune and at a switch, under its own lock, right after it fixes the route. The probe stops
    before its next request (or its next burst chunk), so at most the request already in flight overlaps the stream.
    """
    route = socks or ""
    with _probes_lock:
        for probe in _probes.get(str(provider_id or "")) or []:
            if probe.socks is not None and probe.socks != route:
                probe.cancel.set()


def _check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise PathError("a stream of this provider started on another path, so the probe stopped", no_strike=True)


def _cut(resp, stopped):
    """The burst's wall-clock stop: shut the socket under a read that is still blocked, so it returns now.

    Closing the response from another thread does not wake a blocked recv; shutting the socket down does.
    """
    import socket

    stopped.set()
    raw = getattr(resp, "raw", None)
    # The connection's own socket, or (once http.client has detached it from a will-close connection) the one
    # under the response's file. Both are private attributes, so each is looked up defensively.
    candidates = [getattr(getattr(raw, "_connection", None), "sock", None),
                  getattr(getattr(getattr(getattr(raw, "_fp", None), "fp", None), "raw", None), "_sock", None)]
    for sock in candidates:
        if sock is None:
            continue
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


def _chunks(resp, stopped):
    """The burst body in chunks, ending quietly when the watchdog cut it: what was read by then is the measurement."""
    try:
        yield from resp.iter_content(64 * 1024)
    except Exception:  # noqa: BLE001 - a read broken by the watchdog is the deadline, not a failed path
        if not stopped.is_set():
            raise


def _require_ok(code):
    """Only a 200 may contribute to a score.

    An error page (or an empty 204) is fast on every path, so timing it would rank a path by how quickly the
    provider refuses. The provider is what refused, so this is not the path's fault: no strike.
    """
    if code != 200:
        raise PathError("the provider answered HTTP %d, so this path cannot be judged" % code, no_strike=True)


def _score(parts):
    """The composite score (lower is better) over whichever parts were measured, weights re-normalized."""
    known = [(name, value) for name, value in parts.items() if name in WEIGHTS and value is not None]
    total_weight = sum(WEIGHTS[name] for name, _ in known)
    return sum(WEIGHTS[name] * (1.0 - value) for name, value in known) / total_weight if total_weight else 1.0


def with_stream(detail, stream):
    """A path's detail with its video-segment measurement folded into the score.

    No measurement (no idle line, no channel on that provider, a provider error) leaves the score as the other parts
    made it, with the reason kept. A path slower than STREAM_MIN_RATIO is floored at STREAM_SLOW_FLOOR, so it never
    wins on a fast panel answer it cannot turn into a playing stream.
    """
    detail = dict(detail, stream=stream)
    ratio = (stream or {}).get("ratio")
    if ratio is None:
        return detail
    parts = dict(detail.get("parts") or {})
    parts["stream"] = round(max(0.0, min(1.0, (ratio - 1.0) / (STREAM_FULL_RATIO - 1.0))), 3)
    score = _score(parts)
    keeps_up = ratio >= STREAM_MIN_RATIO
    if not keeps_up:
        score = max(score, STREAM_SLOW_FLOOR)
    return dict(detail, parts=parts, score=round(score, 4), keeps_up=keeps_up)


def _sample_stream(cfg, provider):
    """A stream of this provider that a viewer would actually get: the first one on an enabled channel."""
    pid = provider.get("id")
    for channel in (cfg or {}).get("channels") or []:
        if channel.get("enabled") is False:
            continue
        for stream in channel.get("streams") or []:
            if stream.get("provider") == pid and not stream.get("disabled") and stream.get("stream_id") not in (None, ""):
                return str(stream.get("stream_id"))
    return None


_TS_LIVE = re.compile(r"(/live/[^/?]+/[^/?]+/[0-9]+)(?:\.ts)?(?=$|\?)")


def _hls_url(provider, line, stream_id):
    """The stream's HLS address on that line, the way the engine plays it (HLS first, its .m3u8 form)."""
    from app import providers as providersmod

    url = providersmod.stream_url(provider, line, stream_id)
    return _TS_LIVE.sub(r"\1.m3u8", url or "", count=1)


# A playlist is a few kilobytes. Reading more than this means the address answered with the video itself.
PLAYLIST_MAX_BYTES = 1024 * 1024


def _read_playlist(session, url, proxies, ua, cancel, on_response=None):
    """(text, final URL) of one playlist, read with a byte cap and a wall-clock stop.

    A provider with no HLS form can answer the .m3u8 address with the stream itself (one did: a redirect to an
    endless video body). Reading that as text never ends, so the read stops at PLAYLIST_MAX_BYTES or
    STREAM_SEGMENT_BUDGET, and as soon as the first bytes show it is not a playlist.
    """
    _check_cancel(cancel)
    resp = session.get(url, timeout=STREAM_TIMEOUT, stream=True, headers={"User-Agent": ua}, proxies=proxies)
    if on_response:
        on_response(resp)
    stopped = threading.Event()
    watchdog = threading.Timer(STREAM_SEGMENT_BUDGET, _cut, args=(resp, stopped))
    watchdog.daemon = True
    watchdog.start()
    body = b""
    try:
        if resp.status_code != 200:
            _require_ok(resp.status_code)
        for chunk in _chunks(resp, stopped):
            body += chunk or b""
            head = body.lstrip(b"\xef\xbb\xbf \r\n\t")
            if head and not (head.startswith(b"#EXTM3U") or b"#EXTM3U".startswith(head)):
                break                  # not a playlist: no need to read any further to know
            if len(body) > PLAYLIST_MAX_BYTES or (cancel is not None and cancel.is_set()):
                break
    finally:
        watchdog.cancel()
        final = resp.url
        resp.close()
    _check_cancel(cancel)
    text = body.decode("utf-8", "replace")
    if not text.lstrip("\ufeff \r\n\t").startswith("#EXTM3U") or len(body) > PLAYLIST_MAX_BYTES:
        raise PathError("this stream has no HLS form (its address answers with video, not a playlist), so its "
                        "video was not sampled", no_strike=True)
    return text, final


def _playlist(session, url, proxies, ua, cancel, on_response=None):
    """(segments, final URL) of a media playlist, following one master-playlist hop to its first variant."""
    import urllib.parse

    for _ in range(2):
        text, url = _read_playlist(session, url, proxies, ua, cancel, on_response)
        if "#EXT-X-STREAM-INF" in text:
            # The variant the engine plays: the highest BANDWIDTH (hlsloop), so the speed is judged against the
            # bitrate a viewer actually gets, not the smallest rendition a master happens to list first.
            variants, bandwidth = [], None
            for line in text.splitlines():
                line = line.strip()
                if line.startswith("#EXT-X-STREAM-INF"):
                    found = re.search(r"[:,]BANDWIDTH=(\d+)", line)
                    bandwidth = int(found.group(1)) if found else 0
                elif line and not line.startswith("#") and bandwidth is not None:
                    variants.append((bandwidth, line))
                    bandwidth = None
            if not variants:
                raise PathError("the master playlist lists no variants", no_strike=True)
            url = urllib.parse.urljoin(url, max(variants, key=lambda v: v[0])[1])
            continue
        segments, duration = [], None
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("#EXTINF:"):
                try:
                    duration = float(line[8:].split(",")[0])
                except ValueError:
                    duration = None
            elif line and not line.startswith("#") and duration:
                segments.append((duration, urllib.parse.urljoin(url, line)))
                duration = None
        return segments, url
    raise PathError("the playlist nests more than one master playlist", no_strike=True)


def measure_stream(socks, url, user_agent=None, cancel=None, on_response=None):
    """Time real video segments through one path: how many times faster than real time they arrive.

    Segments are taken one back from the newest (the newest can still be growing at the CDN), and the slowest of
    STREAM_SEGMENTS counts. A segment that has not finished in STREAM_SEGMENT_BUDGET is cut and judged on what
    arrived, so a starved path reports how starved it is instead of holding the round. `on_response` gets each
    open response, so whoever holds the line can cut it the moment a viewer needs that line back.
    """
    import urllib.parse

    from app import USER_AGENT

    ua = user_agent or USER_AGENT
    session, proxies = _session(socks)
    try:
        segments, _ = _playlist(session, url, proxies, ua, cancel, on_response)
        if not segments:
            raise PathError("the playlist has no segments yet", no_strike=True)
        picks = segments[-(STREAM_SEGMENTS + 1):-1] or segments[-1:]
        timings = []
        for duration, segment_url in picks:
            _check_cancel(cancel)
            started = time.monotonic()
            resp = session.get(segment_url, timeout=STREAM_TIMEOUT, stream=True, headers={"User-Agent": ua},
                               proxies=proxies)
            if on_response:
                on_response(resp)
            stopped = threading.Event()
            watchdog = threading.Timer(STREAM_SEGMENT_BUDGET, _cut, args=(resp, stopped))
            watchdog.daemon = True
            watchdog.start()
            read = 0
            try:
                if resp.status_code != 200:
                    resp.close()
                    _require_ok(resp.status_code)
                for chunk in _chunks(resp, stopped):
                    if cancel is not None and cancel.is_set():
                        break
                    read += len(chunk or b"")
            finally:
                watchdog.cancel()
                elapsed = max(time.monotonic() - started, 0.001)
                expected = int(resp.headers.get("Content-Length") or 0)
                resp.close()
            _check_cancel(cancel)
            # A cut segment counts the share of it that arrived. With no length to compare against, the whole
            # duration over the time used is an upper bound: the segment had still not finished by then.
            if stopped.is_set() and not expected and duration > elapsed:
                # Cut, with no length to compare against, before as much time as the segment lasts: its real
                # speed could be anything below duration/elapsed, which may still look fast. Not a measurement.
                continue
            done = min(1.0, read / expected) if expected else 1.0
            ratio = (duration * done) / elapsed
            timings.append({"duration": duration, "seconds": round(elapsed, 2), "bytes": read,
                            "ratio": round(ratio, 2), "complete": not stopped.is_set()})
    except PathError:
        raise
    except Exception as exc:  # noqa: BLE001 - a segment the path could not deliver is the path's answer
        raise PathError(_explain(exc)) from None
    finally:
        session.close()
    if not timings:
        raise PathError("the segments are too long to time within the probe's budget", no_strike=True)
    worst = min(timings, key=lambda t: t["ratio"])
    return {"ratio": worst["ratio"], "segments": timings,
            "host": urllib.parse.urlsplit(picks[0][1]).hostname, "measured_at": time.time()}


def _ts_host(socks, url, user_agent, on_response):
    """The host an MPEG-TS stream's redirects end on, through one path; the body is closed after its first bytes."""
    import urllib.parse

    from app import USER_AGENT

    session, proxies = _session(socks)
    try:
        resp = session.get(url, timeout=STREAM_TIMEOUT, stream=True, headers={"User-Agent": user_agent or USER_AGENT},
                           proxies=proxies)
        on_response(resp)
        try:
            _require_ok(resp.status_code)
            return urllib.parse.urlsplit(resp.url).hostname
        finally:
            resp.close()
    except PathError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise PathError(_explain(exc)) from None
    finally:
        session.close()


def probe_stream(hub, cfg, provider, socks, cancel=None):
    """Measure one provider's video segments through one path, on an idle line held for the length of it.

    The line is taken like an on-demand play takes one (`Hub.vod_hold`), so it counts as busy for every other use,
    and a tune that needs it stops this probe and gets it back at once, exactly as it would stop a movie. No line
    free, no channel of that provider, or no hub: the segments are not measured and the reason is returned instead.
    """
    if hub is None:
        return {"error": "no hub to take a line from"}
    stream_id = _sample_stream(cfg, provider)
    if not stream_id:
        return {"error": "no channel uses this provider, so there is no stream to sample"}
    ts = str(provider.get("format") or "hls").lower() == "ts"
    current = {"resp": None}
    evicted = threading.Event()

    def stop():
        evicted.set()
        if cancel is not None:
            cancel.set()
        if current["resp"] is not None:
            _cut(current["resp"], threading.Event())

    hold = hub.vod_hold(provider.get("id"), "egress probe", stop)
    if hold is None:
        return {"error": "every line of this provider is in use, so its video was not sampled"}
    try:
        if ts:
            # coax plays this provider as MPEG-TS, so HLS segments would measure something its streams never use;
            # the stream is only opened far enough to see which CDN host its redirects land on.
            from app import providers as providersmod

            host = _ts_host(socks, providersmod.stream_url(provider, hold.line, stream_id),
                            provider.get("user_agent") or None, lambda r: current.__setitem__("resp", r))
            return {"error": "this provider is played as MPEG-TS, so its video speed is not sampled", "host": host,
                    "stream_id": stream_id}
        url = _hls_url(provider, hold.line, stream_id)
        return dict(measure_stream(socks, url, user_agent=provider.get("user_agent") or None,
                                   cancel=cancel, on_response=lambda r: current.__setitem__("resp", r)),
                    stream_id=stream_id)
    except PathError as exc:
        if evicted.is_set():
            return {"error": "a viewer needed the line, so the sample stopped"}
        return {"error": str(exc), "no_strike": bool(getattr(exc, "no_strike", False))}
    except Exception as exc:  # noqa: BLE001 - a URL that cannot be built is a gap, not a failed path
        return {"error": _explain(exc)}
    finally:
        hub.vod_release(hold)


def _explain(exc):
    """A short, safe description of a failure.

    The probe URL carries the provider's login (player_api.php?username=...&password=...), and requests puts the
    URL in its exception text, so every message built here is passed through the repo's own redaction. Without
    this, a timeout would print a working username and password into the log and the Settings page. The hub's
    patterns run too: segment URLs carry the login in path form (/movie/<user>/<pass>/<id>.ts), which the
    query-only masks miss, and this text is stored in the egress scores and shown on Settings, where the log
    filter never sees it. (Dec 2026 review)
    """
    name = type(exc).__name__
    from app.providers.net import redact

    text = mask_login(redact(str(exc)))
    try:
        from app.hub import _redact
        text = _redact(text)
    except Exception:  # noqa: BLE001 - redaction help must never break the error path itself
        pass
    if "Missing dependencies for SOCKS" in text or name == "InvalidSchema":
        return "this build has no SOCKS support"
    if name in ("ProxyError", "ConnectTimeout", "ConnectionError"):
        return "the sidecar did not answer on its SOCKS address"
    return "%s: %s" % (name, text[:160])


def test_endpoint(endpoint, providers=None, current_settings=None, hub=None, cfg=None):
    """Test one endpoint on its own: its status and exit IP, the location it is really on, and, for each
    provider, whether that path actually works against that provider's own address.

    This is the per-endpoint counterpart of a round: the user pressed Test on one row and wants the answer for
    that row, including a provider that is slow through it and fast through another.
    """
    out = {"endpoint": endpoint.get("id"), "name": endpoint.get("name") or endpoint.get("id")}
    try:
        out.update(probe_endpoint(endpoint))
    except PathError as exc:
        if endpoint.get("kind") in ("gluetun", "warp") and not getattr(exc, "no_strike", False):
            out["error"] = str(exc)
        else:
            out["note"] = str(exc)
    if out.get("error"):
        return out                     # a tunnel that is not running cannot be measured honestly
    # What the sidecar says it is actually connected to, which is how a country that did not take shows up.
    if endpoint.get("kind") == "gluetun":
        gluetun = out.get("gluetun") or {}
        out["provider"] = gluetun.get("provider")
        out["vpn_type"] = gluetun.get("vpn_type")
        selection = gluetun.get("connected_to") or {}
        if "connected_to" in gluetun:
            out["connected_to"] = selection
            wanted = location_of(endpoint)
            out["location_matches"] = all(
                sorted(x.lower() for x in (selection.get(k) or [])) ==
                sorted(x.lower() for x in (wanted[k] or []))
                for k in ("countries", "cities", "hostnames"))
    # Where this path really leaves from, as close as it can be resolved.
    out["exit"] = locate_exit(endpoint, out)
    out["providers"] = {}
    for provider in (providers or []):
        if direct_only(provider):
            continue                   # never reached through an endpoint, so never measured through one
        url = _probe_url(provider)
        if not url:
            out["providers"][provider.get("id")] = {"error": "no panel or M3U address to probe"}
            continue
        # The same rule as a round: a provider on air through another route is not reached through this one.
        probe = _claim(provider.get("id"))
        try:
            _aim(probe, endpoint.get("socks"))
            live = _live_socks(hub, provider.get("id"))
            if live is not None and (endpoint.get("socks") or "") != live:
                out["providers"][provider.get("id")] = {"error": "a stream of this provider is on air through "
                                                                 "another path, so it is not probed through this one"}
                continue
            detail = measure(endpoint.get("socks"), url, user_agent=provider.get("user_agent") or None,
                             burst_url=_burst_url(provider), cancel=probe.cancel)
            out["providers"][provider.get("id")] = with_stream(
                detail, probe_stream(hub, cfg, provider, endpoint.get("socks"), cancel=probe.cancel))
        except PathError as exc:
            out["providers"][provider.get("id")] = {"error": str(exc)}
        finally:
            _release(probe)
    return out


# Where an address is. ipinfo is what the Status card's public IP already uses; no key, no account. It answers city,
# region (the state in the US) and country, the network that owns the address, and whether it is anycast, which is
# the case where a city means nothing: the panel is served from whichever data center is nearest to the asker.
IPINFO_URL = "https://ipinfo.io"
LOCATION_TTL = 24 * 3600.0
_located = {}                 # {ip: (when, location)}: an address does not move between rounds
_located_lock = threading.Lock()


def _ipinfo(path, proxies=None):
    import requests

    resp = requests.get(IPINFO_URL + path, timeout=(6, 10), proxies=proxies,
                        headers={"User-Agent": "coax", "Accept": "application/json"})
    resp.raise_for_status()
    info = resp.json()
    if not isinstance(info, dict) or not info.get("ip") or info.get("bogon"):
        raise ValueError("no location for that address")
    return {"ip": info.get("ip"), "city": info.get("city") or None, "region": info.get("region") or None,
            "country": info.get("country") or None, "org": info.get("org") or None,
            "anycast": bool(info.get("anycast")), "source": "ipinfo"}


IP_API_URL = "http://ip-api.com/json/%s?fields=status,message,countryCode,regionName,city,as,query"


def _ip_api(ip, proxies=None):
    """ip-api.com's answer for one address, in ipinfo's shape (no key; plain HTTP is all its free tier serves)."""
    import requests

    resp = requests.get(IP_API_URL % ip, timeout=(6, 10), proxies=proxies, headers={"User-Agent": "coax"})
    resp.raise_for_status()
    info = resp.json()
    if not isinstance(info, dict) or info.get("status") != "success":
        raise ValueError("no location for that address")
    return {"ip": info.get("query") or ip, "city": info.get("city") or None, "region": info.get("regionName") or None,
            "country": info.get("countryCode") or None, "org": info.get("as") or None, "anycast": False,
            "source": "ip-api"}


def locate_ip(ip, proxies=None):
    """City, region and country of one address, cached for a day. None when it cannot be resolved.

    `proxies` sends the look-up by a route: a panel's address is asked about through that provider's own path,
    so the panel and this host are not tied together at a third party from the home address.
    """
    now = time.time()
    with _located_lock:
        hit = _located.get(ip)
        if hit and now - hit[0] < LOCATION_TTL:
            return dict(hit[1])
    try:
        found = _ipinfo("/%s/json" % ip, proxies=proxies)
    except Exception as exc:  # noqa: BLE001 - a location is a nicety; the measurement never depends on it
        # ipinfo refuses shared VPN and WARP exits (429) often; a second service, asked by the same route, fills in.
        try:
            found = _ip_api(ip, proxies=proxies)
        except Exception as exc2:  # noqa: BLE001
            log.info("egress: could not locate %s (%s, then %s)", ip, type(exc).__name__, type(exc2).__name__)
            return None
    with _located_lock:
        _located[ip] = (now, found)
    return dict(found)


def locate_exit(endpoint, check=None):
    """Where traffic through this endpoint really leaves from.

    Asked through the endpoint itself, so the answer is the address a provider sees, whatever the sidecar reports.
    When that fails, the sidecar's own view is used: Gluetun's public-IP look-up, or WARP's trace (country only).
    WARP adds the Cloudflare data center its tunnel lands in; Gluetun adds what the container says it is.
    """
    check = check or {}
    found = None
    try:
        found = _ipinfo("/json", proxies=proxies_of(endpoint.get("socks")))
    except Exception as exc:  # noqa: BLE001 - fall back to what the sidecar knows
        log.info("egress: could not locate the exit of %s (%s)", endpoint.get("id"), type(exc).__name__)
    gluetun = check.get("gluetun") or {}
    if not found and gluetun.get("public_ip"):
        found = {k: gluetun.get(k) for k in ("city", "region", "country", "org")}
        found.update(ip=gluetun.get("public_ip"), anycast=False, source="gluetun")
    if not found and check.get("public_ip"):
        found = locate_ip(check["public_ip"]) or {"ip": check["public_ip"], "country": check.get("location"),
                                                  "source": "warp trace"}
    found = dict(found or {})
    if endpoint.get("kind") == "warp" and (check.get("colo") or check.get("warp")):
        found["warp"] = {"state": check.get("warp"), "colo": check.get("colo"),
                         "country": check.get("location")}
    if gluetun:
        found["gluetun"] = {k: gluetun.get(k) for k in ("status", "provider", "vpn_type", "connected_to")
                            if gluetun.get(k) is not None}
    found["checked_at"] = time.time()
    return found


def _panel_host(provider):
    """The host this provider's panel (or M3U) is reached at."""
    import urllib.parse

    url = _probe_url(provider)
    return (urllib.parse.urlsplit(url).hostname or "") if url else ""


def locate_panel(provider):
    """Where a provider's panel is (see `locate_host`)."""
    host = _panel_host(provider)
    if not host:
        return {"error": "no panel or M3U address"}
    return locate_host(provider, host)


def locate_host(provider, host):
    """Where one of a provider's hosts is: the address it resolves to here, and that address's location.

    Resolved locally, so for a host behind geo-DNS the address can differ from the one an exit far away is given;
    an anycast address (Cloudflare and the like) is flagged, because its city is only the nearest data center. The
    look-up itself goes by the provider's own route.
    """
    import socket

    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError as exc:
        return {"host": host, "error": "the name did not resolve (%s)" % type(exc).__name__}
    addresses = []
    for info in infos:
        address = info[4][0]
        if address not in addresses:
            addresses.append(address)
    # IPv4 first: it is what the probes and streams use when both exist.
    addresses.sort(key=lambda a: ":" in a)
    out = {"host": host, "ips": addresses[:4], "checked_at": time.time()}
    try:
        from app.providers import net
        route = net.proxies_for(provider.get("id"), kind=provider.get("type"))
    except Exception:  # noqa: BLE001 - no route known: the look-up goes direct, as before
        route = None
    found = locate_ip(addresses[0], proxies=route) if addresses else None
    if found:
        out.update({k: found.get(k) for k in ("ip", "city", "region", "country", "org", "anycast")})
    else:
        out["ip"] = addresses[0] if addresses else None
        out["error"] = "could not look up where it is"
    return out


def _keep_known(found, before):
    """A refused look-up (ipinfo rate-limits shared VPN and WARP exits) keeps the last known place of that host."""
    before = before or {}
    if not found.get("country") and before.get("country") and before.get("host") == found.get("host"):
        return dict(before, ips=found.get("ips") or before.get("ips"))
    return found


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

    def test(self, endpoint, providers):
        """`test_endpoint` under the round's lock, so a Test press and a timer round never probe at the same time."""
        if not self._lock.acquire(timeout=0):
            raise PathError("a measurement is already running; test this endpoint again when it finishes")
        try:
            return test_endpoint(endpoint, providers, hub=self.hub, cfg=self.store.get())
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
        providers = [p for p in cfg.get("providers") or [] if p.get("enabled", True) and not direct_only(p)]
        if provider_ids:
            providers = [p for p in providers if p.get("id") in provider_ids]

        # Credentials and tunnel state first, once per endpoint (not once per provider): a Gluetun control server
        # answers for the whole container, and the answer is what tells a bad key from a slow path.
        checks = {}
        for endpoint in endpoints:
            try:
                checks[endpoint["id"]] = probe_endpoint(endpoint)
            except PathError as exc:
                # A note is a gap in what can be read; an error means the path itself is not use.
                checks[endpoint["id"]] = {"note": str(exc)} if getattr(exc, "no_strike", False) \
                    else {"error": str(exc)}
            if not checks[endpoint["id"]].get("error"):
                checks[endpoint["id"]]["exit"] = locate_exit(endpoint, checks[endpoint["id"]])
        settings["checks"] = checks
        if not providers:   # the checks are kept: the DRM relay reads WARP's country, also with FastChannels only
            _save(self.store, settings, "no enabled provider to measure")
            return {"skipped": "no providers"}
        # Where each panel is, so a path's exit can be read against it. Cached per address, so this is one DNS
        # look-up per provider in a normal round.
        known = {p.get("id") for p in cfg.get("providers") or []}
        panels = {pid: v for pid, v in (settings.get("panels") or {}).items() if pid in known}
        for provider in providers:
            before = panels.get(provider.get("id")) or {}
            found = _keep_known(locate_panel(provider), before)
            if before.get("cdn"):
                found["cdn"] = before["cdn"]          # replaced below once this round has sampled the video
            panels[provider.get("id")] = found
        settings["panels"] = panels

        report = {}
        failed = set()          # endpoints that failed to answer at least one provider this round
        for provider in providers:
            pid = provider.get("id")
            url = _probe_url(provider)
            if not url:
                report[pid] = {"error": "this provider has no panel or M3U address to probe"}
                continue
            row = settings["scores"].setdefault(pid, {})
            # A provider with a stream on air already talks to its panel from one address. Measuring it through the
            # others in the same round would show the account at several exit IPs at once, which is what gets a
            # line flagged - and nothing measured that way would be a path the stream could take anyway, since a
            # live stream keeps its route for its whole life. So while a provider is playing, only the route it is
            # already using is exercised; the others are scored again once it is off air.
            probe = _claim(pid)
            try:
                # Direct is measured like any endpoint (it is the default an endpoint has to beat); it is never
                # struck or cooled down, since it is what everything falls back to anyway.
                for endpoint in _round_paths(endpoints):
                    # Claimed before the live check, and checked again for every endpoint: a tune that starts after
                    # this point either shows up as live here or finds the claim and cancels the probe (yield_to).
                    _aim(probe, endpoint.get("socks"))
                    live = _live_socks(self.hub, pid)
                    if live is not None and (endpoint.get("socks") or "") != live:
                        row.setdefault(endpoint["id"], dict(row.get(endpoint["id"]) or {}))
                        # Not measured this round, but its last result still stands: the stream on air says
                        # nothing about this path, and blanking it left the next tune with nothing but direct.
                        row[endpoint["id"]]["note"] = "not measured: a stream of this provider is on air elsewhere"
                        continue
                    if endpoint.get("cooldown_until", 0) > time.time():
                        row[endpoint["id"]] = dict(row.get(endpoint["id"]) or {}, error="cooling down", score=None)
                        continue
                    check = checks.get(endpoint["id"]) or {}
                    if check.get("error"):
                        # The tunnel is down, so the measurement would only time out; keep the reason instead. It
                        # counts as a failed round for the endpoint: otherwise a dead tunnel never cools down and
                        # every new tune keeps being sent into it instead of falling back to direct.
                        failed.add(endpoint["id"])
                        row[endpoint["id"]] = dict(row.get(endpoint["id"]) or {}, error=check["error"], score=None)
                        continue
                    try:
                        detail = measure(endpoint.get("socks"), url,
                                         bitrate_mbps=_bitrate(cfg, pid, self.hub),
                                         user_agent=provider.get("user_agent") or None,
                                         burst_url=_burst_url(provider), cancel=probe.cancel)
                    except PathError as exc:
                        if getattr(exc, "no_strike", False):
                            # Keep whatever history this pair already has: one bad round must not erase the evidence
                            # the next automatic decision is based on, it only marks this round as unanswered.
                            row[endpoint["id"]] = dict(row.get(endpoint["id"]) or {}, error=str(exc), score=None)
                            log.info("egress %s for provider %s: %s", endpoint["id"], pid, exc)
                            continue
                        # Counted once per round, not once per provider: the endpoint is a shared path, so three
                        # providers failing through one dead exit in a single round is one piece of evidence, and
                        # charging it three times put the endpoint into cooldown after one bad round.
                        if endpoint["id"] != DIRECT:
                            failed.add(endpoint["id"])
                        row[endpoint["id"]] = dict(row.get(endpoint["id"]) or {}, error=str(exc), score=None)
                        log.warning("egress %s for provider %s: %s", endpoint["id"], pid, exc)
                        continue
                    endpoint["strikes"] = 0
                    endpoint["cooldown_until"] = 0.0
                    failed.discard(endpoint["id"])
                    detail = with_stream(detail, probe_stream(self.hub, cfg, provider, endpoint.get("socks"),
                                                              cancel=probe.cancel))
                    previous = row.get(endpoint["id"])
                    if detail.get("keeps_up") is None and (previous or {}).get("keeps_up") is False:
                        # No new video sample this round (every line busy, say): the last one said this path starves
                        # the stream, and a panel-only reading is no evidence that it stopped doing so.
                        detail = dict(detail, keeps_up=False, score=max(detail["score"], STREAM_SLOW_FLOOR),
                                      stream=dict((previous or {}).get("stream") or {},
                                                  note="last video sample; none this round"))
                    if detail.get("keeps_up") is False:
                        # Proof that this path cannot feed the stream outweighs its earlier rounds: a median over
                        # panel-only history would otherwise keep it in first place for rounds after the evidence.
                        previous = None
                    median, history = _remember(previous, detail["score"])
                    detail = dict(detail, score=median, history=history, sample=detail["score"])
                    row[endpoint["id"]] = detail
                    report.setdefault(pid, {})[endpoint["id"]] = detail
                    log.info("egress %s for provider %s scored %.3f (ttfb %d ms, jitter %d ms, %s, "
                             "recovery %d ms)", endpoint["id"], pid, detail["score"], detail["ttfb_ms"],
                             detail["jitter_ms"],
                             "throughput unknown" if detail["mbps"] is None
                             else "%.1f Mbit/s" % detail["mbps"], detail["recovery_ms"])
            finally:
                _release(probe)

        # Where each provider's video really comes from: the CDN host its stream was fetched from this round (the
        # chosen path's sample when there is one), which is a different host from the panel and is what a viewer's
        # stream depends on.
        for provider in providers:
            pid = provider.get("id")
            row = settings["scores"].get(pid) or {}
            pick = (settings.get("automatic") or {}).get(pid) or (settings.get("assignments") or {}).get(pid)
            hosts = [((row.get(e) or {}).get("stream") or {}).get("host") for e in [pick] + list(row)]
            hosts = [h for h in hosts if h]
            if hosts:
                entry = settings["panels"].setdefault(pid, {})
                cdn = _keep_known(locate_host(provider, hosts[0]), entry.get("cdn"))
                cdn["hosts"] = sorted(set(hosts))
                entry["cdn"] = cdn

        # One strike per endpoint per round, however many providers failed through it, and the cooldown doubles
        # across consecutive rounds that keep failing. It only resets once the endpoint answers again, so a path
        # that fails, waits out its cooldown and fails again backs off further instead of retrying every minute.
        now = time.time()
        for endpoint in endpoints:
            if endpoint["id"] in failed:
                endpoint["strikes"] = int(endpoint.get("strikes") or 0) + 1
                if endpoint["strikes"] >= MAX_STRIKES:
                    backoff = min(COOLDOWN_MAX, COOLDOWN_START * (2 ** (endpoint["strikes"] - MAX_STRIKES)))
                    endpoint["cooldown_until"] = now + backoff
                    log.warning("egress: endpoint %s cooling down for %.0fs after %d failed round(s)",
                                endpoint["id"], backoff, endpoint["strikes"])

        # A provider with no reachable endpoint at all is recorded honestly, and its traffic stays direct.
        for provider in providers:
            pid = provider.get("id")
            best = _best_for(settings, pid)
            # Only automatic mode with nothing chosen by hand may move a provider. A per-provider assignment or a
            # default endpoint is the user's decision, and a round must not overwrite it with its own pick.
            choosing = settings.get("mode") == "auto" and not settings.get("default_endpoint")
            if choosing and pid in (settings.get("assignments") or {}):
                # Chosen by hand: automatic does not touch this provider, and its old automatic pick is dropped so
                # the two maps cannot disagree about where it goes.
                settings["automatic"].pop(pid, None)
                continue
            if choosing and best:
                # Hysteresis: stay on the current path unless the candidate is better by more than the noise
                # margin, so a provider's address does not flap between rounds on a reading that means nothing.
                # Only for a current path that is still usable: holding on to a disabled or cooling endpoint would
                # keep serving direct while a perfectly good one is available, which is worse than one switch.
                current = (settings.get("automatic") or {}).get(pid)
                current_slow = (((settings.get("scores") or {}).get(pid) or {}).get(current) or {}).get(
                    "keeps_up") is False
                # Moving back to direct needs no margin: _best_for already says no endpoint is clearly better.
                if current and current != best and best != DIRECT and _endpoint_usable(settings, current) \
                        and not current_slow \
                        and not _worth_switching(settings, pid, current, best):
                    best = current
                # Recorded separately from `assignments`: that map is the user's decisions, and a round writing
                # its own pick there would make the next round mistake it for one and stop choosing altogether.
                settings["automatic"][pid] = best
                log.info("egress: provider %s automatic -> %s", pid, best)
            elif choosing:
                settings["automatic"].pop(pid, None)
                remaining = (settings.get("scores") or {}).get(pid) or {}
                if all((c or {}).get("score") is None for c in remaining.values()):
                    log.warning("egress: provider %s has no reachable endpoint; using direct until one "
                                "answers", pid)
        settings["last_run"] = time.time()
        settings["last_error"] = ""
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
            interval = max(5.0, float(settings.get("interval_minutes") or 360)) * 60.0
            if self._stop.wait(interval):
                return
            try:
                if (self.store.get().get("egress") or {}).get("enabled"):
                    self.run_once()
            except Exception:  # noqa: BLE001 - the prober never takes coax down
                log.exception("egress: measurement round failed")


def _round_paths(endpoints):
    """What a round measures for each provider: direct first, then every enabled endpoint."""
    return [{"id": DIRECT, "socks": None, "kind": DIRECT}] + list(endpoints)


def _endpoint_usable(settings, endpoint_id):
    """Whether a named endpoint could carry traffic right now: it exists, is enabled, and is not cooling down."""
    if not endpoint_id or endpoint_id == DIRECT:
        return True
    endpoint = endpoints_by_id(settings).get(endpoint_id)
    if endpoint is None or not endpoint.get("enabled", True):
        return False
    return not (endpoint.get("cooldown_until") or 0) > time.time()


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
    """A private copy of the `egress` block, with defaults filled.

    A deep copy matters: `update` only copies the top level, so `settings["scores"]` and `endpoints` would be the
    very objects the store is holding, and a round would mutate live config in place, outside the store's lock and
    without going through validation. The round then writes its result back through `store.update`.
    """
    merged = default_settings()
    if isinstance(block, dict):
        merged.update(copy.deepcopy(block))
    return merged


def _save(store, settings, error=None):
    """Write a round's results without undoing anything the user saved while it ran.

    A round copies the egress block, then spends seconds to minutes measuring. Replacing the whole block on the way
    out silently reverts a Settings save made meanwhile: the mode, the enabled flag, the default endpoint, a
    hand-made assignment and a removed endpoint all snap back to what the round started with. So the fields the
    round actually owns are written (scores, checks, automatic, the measurement timestamps, and strikes/cooldown on
    the endpoints it measured), and everything the form owns is left as the store has it now.
    """
    if error is not None:
        settings["last_error"] = error

    def mutate(cfg):
        current = cfg.get("egress") if isinstance(cfg.get("egress"), dict) else {}
        merged = default_settings()
        merged.update(copy.deepcopy(current))
        for key in ("scores", "checks", "panels", "automatic", "last_run", "last_error"):
            if key in settings:
                merged[key] = settings[key]
        # Endpoint health only, matched by id: the form's own fields for those rows win, and an endpoint the user
        # removed while the round ran is not resurrected.
        health = {e.get("id"): e for e in endpoints_of(settings)}
        # A row whose address was edited while the round ran keeps its id but is a different path: what the round
        # measured belongs to the old listener, so none of it (strikes, scores, checks, picks) is attached to the new.
        edited = {e.get("id") for e in endpoints_of(merged)
                  if e.get("id") in health and _path_of(e) != _path_of(health[e.get("id")])}
        rows = []
        for endpoint in endpoints_of(merged):
            fresh = health.get(endpoint.get("id"))
            if fresh is not None and endpoint.get("id") not in edited:
                endpoint = dict(endpoint)
                for key in ("strikes", "cooldown_until"):
                    endpoint[key] = fresh.get(key, endpoint.get(key))
            rows.append(endpoint)
        merged["endpoints"] = rows
        # The round may have picked an endpoint the user deleted while it was measuring. A dangling reference fails
        # validation, which would reject this save entirely and lose the whole round, so drop it here as well as in
        # the Settings merge; the next round picks from what is left.
        live = {e.get("id") for e in rows} - edited
        if edited:
            stored_scores = (current.get("scores") or {}) if isinstance(current, dict) else {}
            for provider_id, row in (merged.get("scores") or {}).items():
                for endpoint_id in edited & set(row or {}):
                    previous = (stored_scores.get(provider_id) or {}).get(endpoint_id)
                    if previous is None:
                        row.pop(endpoint_id, None)
                    else:
                        row[endpoint_id] = previous
            merged["checks"] = {e: c for e, c in (merged.get("checks") or {}).items() if e not in edited}
        merged["automatic"] = {p: e for p, e in (merged.get("automatic") or {}).items()
                               if e in live or e == DIRECT}
        merged["scores"] = {p: {e: d for e, d in (row or {}).items() if e in live or e in edited or e == DIRECT}
                            for p, row in (merged.get("scores") or {}).items()}
        cfg["egress"] = merged

    try:
        store.update(mutate)
    except Exception:  # noqa: BLE001 - a failed save must never kill the prober
        log.exception("egress: could not save the measurement result")


def _is_loopback_socks(socks):
    """True for a SOCKS address on the loopback: a sidecar sharing coax's own network namespace (or the host's)."""
    host = str(socks or "").rpartition(":")[0].strip("[]").lower()
    return host in ("127.0.0.1", "localhost", "::1")


def _path_of(endpoint):
    """What makes two rows with one id the same path: where the traffic goes, and which server reports on it."""
    return (str(endpoint.get("socks") or "").strip().lower(),
            str(endpoint.get("control_url") or "").strip().rstrip("/").lower())


def _live_socks(hub, provider_id):
    """The SOCKS address a provider's playing stream is using, or None when it has none.

    Mirrors `net.proxies_for`, and must agree with it on what "direct" looks like: `Hub.live_egress` answers
    `NO_LIVE` (a sentinel) when nothing of that provider is on air, `""` when the stream is going out directly,
    and otherwise the SOCKS address. A round must not measure a provider that is on air from a second exit, so
    the caller compares this against each endpoint's own address.
    """
    if hub is None:
        return None
    from app.providers.net import NO_LIVE

    try:
        route = hub.live_egress(provider_id)
    except Exception:  # noqa: BLE001 - a prober runs without a hub, and a hub error must not stop a round
        return None
    if route is NO_LIVE:
        return None
    return route or ""      # "" is direct, and must stay distinguishable from "no live stream"


def _server_for(provider, line):
    """The address this line is actually served from: its own server when set, else the provider's."""
    return ((line or {}).get("server") or "").strip() or (provider.get("server") or "").strip()


def _probe_line(provider):
    """The line a probe logs in with: the same idle enabled line catalog and guide calls use, so a probe never
    takes the login of a line a viewer is watching when another is free."""
    from app.providers.xtream import first_line
    from app.providers.net import ProviderError

    try:
        return first_line(provider)
    except ProviderError:
        return {}


def _probe_url(provider):
    """The address that decides whether that provider's streams will play: its panel, else its M3U.

    An Xtream panel only answers usefully when authenticated: the bare root is a 404 on a real provider, which
    would measure a path by how fast it serves an error. So the login is included when coax has it.
    """
    lines = provider.get("lines") or []
    line = _probe_line(provider)
    # The line's own server when it has one: a provider can put a line on a different host, and measuring the
    # provider's host instead would judge a path by an address this line's traffic never reaches.
    server = _server_for(provider, line)
    if server:
        if not server.startswith(("http://", "https://")):
            server = "http://" + server
        base = server.rstrip("/")
        if provider.get("type") == "xtream" and lines:
            if line.get("username") and line.get("password"):
                import urllib.parse

                return "%s/player_api.php?%s" % (base, urllib.parse.urlencode(
                    {"username": line["username"], "password": line["password"]}))
        return base + "/"
    m3u = (provider.get("m3u_url") or "").strip()
    if m3u:
        return m3u
    return ""


def _burst_url(provider):
    """A payload big enough to judge throughput by: the provider's own playlist, not its front page.

    The paced latency probe wants the smallest useful answer; headroom wants a body worth reading for long enough
    to leave slow start behind. A panel's root is neither, so the playlist is used and the read stops at
    PROBE_BURST_BYTES or PROBE_BURST_SECONDS, whichever comes first.
    """
    lines = provider.get("lines") or []
    line = _probe_line(provider)
    server = _server_for(provider, line)
    if server and provider.get("type") == "xtream" and lines:
        if line.get("username") and line.get("password"):
            if not server.startswith(("http://", "https://")):
                server = "http://" + server
            import urllib.parse

            return "%s/get.php?%s" % (server.rstrip("/"), urllib.parse.urlencode(
                {"username": line["username"], "password": line["password"], "type": "m3u_plus", "output": "ts"}))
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
