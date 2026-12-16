"""Cloudflare API for the tunnel's account mode: Test (read-only) and Connect.

Connect creates or reuses a tunnel named coax-<hostname with dots as dashes>, points the hostname at coax's tunnel
port, and adds a proxied CNAME to <tunnel id>.cfargotunnel.com when the token may edit DNS. A record already there
that points elsewhere is never changed. Permissions: Account > Cloudflare Tunnel > Edit and Zone > DNS > Edit.
"""
import json
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.cloudflare.com/client/v4"
TIMEOUT = 15
SERVICE = "http://127.0.0.1:7781"


class CloudflareError(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: this credentialed client should never follow one to another origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)
_READ_LIMIT = 2 * 1024 * 1024


def _read_capped(resp):
    data = resp.read(_READ_LIMIT + 1)
    if len(data) > _READ_LIMIT:
        raise CloudflareError("Cloudflare answer is larger than %d bytes" % _READ_LIMIT)
    return data


def _call(token, method, path, body=None, **params):
    """(HTTP status, parsed answer). Never raises for an HTTP error; raises CloudflareError when unreachable."""
    url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": "Bearer " + token, "Content-Type": "application/json", "User-Agent": "coax"})
    try:
        with _OPENER.open(req, timeout=TIMEOUT) as resp:
            return resp.status, json.loads(_read_capped(resp) or b"{}")
    except urllib.error.HTTPError as exc:
        try:
            return exc.code, json.loads(_read_capped(exc) or b"{}")
        except (ValueError, CloudflareError):
            return exc.code, {}
    except (OSError, ValueError) as exc:
        raise CloudflareError("cannot reach Cloudflare: %s" % exc) from None


def _why(answer):
    errors = (answer or {}).get("errors") or []
    return "; ".join(str(e.get("message") or e) for e in errors if isinstance(e, dict)) or "no details"


def _ok(token, method, path, body=None, what="", **params):
    status, answer = _call(token, method, path, body, **params)
    if status >= 400 or not answer.get("success", False):
        raise CloudflareError("%s: Cloudflare said %s (%s)" % (what or path, _why(answer), status))
    return answer.get("result")


def _zone(token, hostname):
    """The zone holding hostname (its longest matching suffix), or raise."""
    labels = hostname.split(".")
    for i in range(len(labels) - 1):
        name = ".".join(labels[i:])
        found = _ok(token, "GET", "/zones", what="Looking up the domain", name=name)
        if found:
            return found[0]
    raise CloudflareError("no domain of %s is in this Cloudflare account (or the token cannot see it)"
                          % ".".join(labels[-2:]))


def tunnel_name(hostname):
    # Dashes doubled, then dots as dashes: a.b.example.com and a-b.example.com must never share a tunnel.
    return "coax-" + hostname.replace("-", "--").replace(".", "-")


def target(tunnel_id):
    return tunnel_id + ".cfargotunnel.com"


def test(token, hostname):
    """Check the token and hostname without changing anything."""
    try:
        zone = _zone(token, hostname)
        acc = zone["account"]["id"]
        verify = ("/accounts/%s/tokens/verify" % acc) if token.startswith("cfat_") else "/user/tokens/verify"
        state = (_ok(token, "GET", verify, what="Checking the token") or {}).get("status")
        tunnels = _call(token, "GET", "/accounts/%s/cfd_tunnel" % acc, per_page=1)[0] < 400
        status, answer = _call(token, "GET", "/zones/%s/dns_records" % zone["id"], name=hostname)
        dns = status < 400
    except CloudflareError as exc:
        return {"ok": False, "message": str(exc)}
    records = (answer.get("result") or []) if dns else []
    out = {"ok": state == "active" and tunnels, "zone": zone["name"], "account": zone["account"].get("name", ""),
           "tunnels": tunnels, "dns": dns}
    notes = ["Token %s" % (state or "unknown"), "domain %s" % zone["name"]]
    # Listing proves Read only; Edit shows at Connect.
    notes.append("can see tunnels (Connect also needs Account > Cloudflare Tunnel > Edit)" if tunnels
                 else "cannot read tunnels (needs Account > Cloudflare Tunnel > Edit)")
    notes.append("can read DNS" if dns else "cannot read DNS, so the record will be shown to add by hand")
    if records and not any(r.get("type") == "CNAME" and str(r.get("content", "")).endswith(".cfargotunnel.com")
                           for r in records):
        notes.append("%s already has a %s record (%s) that Connect will not change"
                     % (hostname, records[0].get("type"), records[0].get("content")))
    out["message"] = "; ".join(notes) + "."
    return out


def connect(token, hostname, saved):
    """Create or reuse the tunnel and its DNS record. Returns what to store, plus dns, record and message."""
    try:
        zone = _zone(token, hostname)
        acc, zid = zone["account"]["id"], zone["id"]
    except CloudflareError:
        # A token with tunnel rights but none on the domain: the tunnel still works, the record is added by hand.
        accounts = _ok(token, "GET", "/accounts", what="Looking up the account") or []
        if len(accounts) != 1:
            raise
        acc, zid = accounts[0]["id"], ""
    base = "/accounts/%s/cfd_tunnel" % acc
    tid = None
    if saved.get("tunnel_id") and saved.get("account_id") == acc:
        status, answer = _call(token, "GET", "%s/%s" % (base, saved["tunnel_id"]))
        if status < 400 and not (answer.get("result") or {}).get("deleted_at"):
            tid = saved["tunnel_id"]
    if tid is None:
        found = _ok(token, "GET", base, what="Listing tunnels", name=tunnel_name(hostname), is_deleted="false")
        if found:
            tid = found[0]["id"]
    if tid is None:
        tid = _ok(token, "POST", base, {"name": tunnel_name(hostname), "config_src": "cloudflare"},
                  what="Creating the tunnel")["id"]
    secret = _ok(token, "GET", "%s/%s/token" % (base, tid), what="Reading the tunnel token")
    _ok(token, "PUT", "%s/%s/configurations" % (base, tid), {"config": {"ingress": [
        {"hostname": hostname, "service": SERVICE, "originRequest": {}},
        {"service": "http_status:404"}]}}, what="Pointing the tunnel at coax")
    record = {"type": "CNAME", "name": hostname, "content": target(tid), "proxied": True}
    out = {"account_id": acc, "zone_id": zid, "tunnel_id": tid, "tunnel_token": secret, "dns_record_id": "",
           "record": record}
    status, answer = _call(token, "GET", "/zones/%s/dns_records" % zid, name=hostname) if zid else (403, {})
    if status >= 400:
        return dict(out, dns="manual", message="The tunnel is ready, but this token cannot edit DNS. Add this record "
                    "in Cloudflare: CNAME %s to %s, proxied." % (hostname, target(tid)))
    existing = answer.get("result") or []
    mine = [r for r in existing if r.get("type") == "CNAME" and r.get("content") == target(tid)]
    if mine:
        return dict(out, dns="exists", dns_record_id=mine[0].get("id", ""), message="Tunnel set up. The DNS record "
                    "was already in place.")
    ours = [r for r in existing if saved.get("dns_record_id") and r.get("id") == saved["dns_record_id"]
            and r.get("type") == "CNAME" and str(r.get("content", "")).endswith(".cfargotunnel.com")]
    if ours:   # coax's own record, still naming a tunnel that was replaced
        status, answer = _call(token, "PATCH", "/zones/%s/dns_records/%s" % (zid, ours[0]["id"]), {"content": target(tid)})
        if status < 400 and answer.get("success", False):
            return dict(out, dns="updated", dns_record_id=ours[0]["id"], message="Tunnel set up. coax's DNS record "
                        "now points at the new tunnel.")
    if existing:
        other = existing[0]
        return dict(out, dns="conflict", message="The tunnel is ready, but %s already has a %s record (%s). coax "
                    "never changes it: delete it in Cloudflare or pick another hostname, then Connect again."
                    % (hostname, other.get("type"), other.get("content")))
    status, answer = _call(token, "POST", "/zones/%s/dns_records" % zid, record)
    if status >= 400 or not answer.get("success", False):
        return dict(out, dns="manual", message="The tunnel is ready, but the DNS record could not be added (%s). "
                    "Add it in Cloudflare: CNAME %s to %s, proxied." % (_why(answer), hostname, target(tid)))
    return dict(out, dns="created", dns_record_id=(answer.get("result") or {}).get("id", ""),
                message="Tunnel set up. DNS record added.")
