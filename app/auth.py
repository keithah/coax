"""Sign-in: accounts, sessions, device tokens and a limit on failed sign-ins.

Local means the connecting address is loopback, a private LAN range or Tailscale's 100.64.0.0/10; no header is
ever read to decide it. Accounts are kept in /data/users.json, sessions in /data/sessions.json and devices in
/data/devices.json (all 0600), outside config.json, so they never reach a backup or its download and a restore never
brings an old account back.
"""
import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import threading
import time

from app.config import atomic_write

LOCAL_NETS = [ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
    "fc00::/7", "fe80::/10", "100.64.0.0/10")]
SESSION_DAYS = 30
DEVICE_DAYS = 180   # a device unused this long is refused, and dropped at the next start
DEVICE_KINDS = ("app", "tv", "home")
TOUCH_EVERY = 60.0
# A TV's link: how long, how often it asks, how many wait in all and from one address, the code's length.
LINK_SECONDS, LINK_POLL, LINK_MAX, LINK_EACH, LINK_LENGTH = 600, 3, 200, 3, 6
FAIL_LIMIT = 10
FAIL_WINDOW = 900.0
MIN_PASSWORD = 8
LONG_PIN = 6   # a manager's or an admin's: 4 digits are guessed in days, the tries let through in between
APP_ALPHABET, APP_LENGTH = "abcdefghjkmnpqrstuvwxyz23456789", 16   # about 79 bits; no 0/o, 1/l/i to misread on a TV
COOKIE = "coax_session"
UNREADABLE = "coax cannot read its accounts file (users.json). Restore it, or remove it to start over."
ROLES = ("viewer", "recorder", "manager", "admin")   # ascending
_N, _R, _P = 2 ** 14, 8, 1


def is_local_ip(ip):
    try:
        addr = ipaddress.ip_address(str(ip or "").split("%")[0])
    except ValueError:
        return False
    if getattr(addr, "ipv4_mapped", None):
        addr = addr.ipv4_mapped
    return any(addr in net for net in LOCAL_NETS if net.version == addr.version)


def _b64(raw):
    return base64.b64encode(raw).decode("ascii")


def hash_password(password):
    salt = secrets.token_bytes(16)
    key = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=_N, r=_R, p=_P)
    return "scrypt$%d$%d$%d$%s$%s" % (_N, _R, _P, _b64(salt), _b64(key))


def verify_password(password, stored):
    try:
        kind, n, r, p, salt, key = stored.split("$")
        if kind != "scrypt":
            return False
        want = base64.b64decode(key)
        got = hashlib.scrypt(password.encode("utf-8"), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                             dklen=len(want))
    except (ValueError, TypeError, AttributeError):
        return False
    return hmac.compare_digest(got, want)


_DUMMY = hash_password(secrets.token_hex(8))   # an unknown name still costs one scrypt, so timing hides names


def _load(path, default):
    try:
        with open(path) as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return default


def _save(path, data):
    atomic_write(path, json.dumps(data, indent=1).encode("utf-8"))


def role_at_least(role, minimum):
    """True when role is minimum or above it. A role coax does not know is below viewer."""
    need = ROLES.index(minimum)
    return role in ROLES and ROLES.index(role) >= need


def lower_role(role, cap):
    """The lower of the two. A role coax does not know stays as it is: no access."""
    return cap if role_at_least(role, cap) else role


class Users:
    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "users.json")
        self.lock = threading.Lock()

    def _all(self):
        data = _load(self.path, [])
        return [u for u in data if isinstance(u, dict) and u.get("name") and u.get("hash")] if isinstance(data, list) else []

    def _find(self, users, name):
        key = str(name or "").strip().casefold()
        return next((u for u in users if u["name"].casefold() == key), None)

    def list(self):
        return [u["name"] for u in self._all()]

    @staticmethod
    def _role(user):
        return user.get("role", "admin")   # accounts from before roles have none

    def role(self, name):
        """The account's role, or None when there is no such account."""
        user = self._find(self._all(), name)
        return self._role(user) if user else None

    def detail(self):
        return [{"name": u["name"], "role": self._role(u), "app": bool(u.get("app")), "pin": bool(u.get("pin"))}
                for u in self._all()]

    @staticmethod
    def _check_role(role):
        if role not in ROLES:
            raise ValueError("A role is one of %s." % ", ".join(ROLES))

    def _keep_an_admin(self, users, user):
        """Called before user is deleted or loses the admin role."""
        if [u for u in users if self._role(u) == "admin"] == [user]:
            raise ValueError("%s is the only admin: make another account an admin first." % user["name"])

    def empty(self):
        return not self._all()

    def none_made(self):
        """True when no account was ever made or the file is gone. False for one that cannot be read, which empty() calls
        empty too."""
        try:
            with open(self.path) as handle:
                return json.load(handle) == []
        except FileNotFoundError:
            return True
        except (OSError, ValueError):
            return False

    @staticmethod
    def _check_password(password):
        if not isinstance(password, str) or len(password) < MIN_PASSWORD:
            raise ValueError("Passwords need at least %d characters." % MIN_PASSWORD)

    def add(self, name, password, role="admin"):
        name = str(name or "").strip()
        if not name or len(name) > 64:
            raise ValueError("A user name needs 1 to 64 characters.")
        self._check_password(password)
        self._check_role(role)
        with self.lock:
            users = self._all()
            if not users and not self.none_made():
                raise ValueError(UNREADABLE)   # saving would replace every account in it
            if self._find(users, name):
                raise ValueError("There is already an account named %s." % name)
            if not users and role != "admin":
                raise ValueError("The first account must be an admin.")
            users.append({"name": name, "hash": hash_password(password), "role": role})
            _save(self.path, users)

    def set_password(self, name, password):
        self._check_password(password)
        with self.lock:
            users = self._all()
            user = self._find(users, name)
            if not user:
                raise ValueError("There is no account named %s." % name)
            user["hash"] = hash_password(password)
            _save(self.path, users)
        return user["name"]

    def set_role(self, name, role):
        self._check_role(role)
        with self.lock:
            users = self._all()
            user = self._find(users, name)
            if not user:
                raise ValueError("There is no account named %s." % name)
            if role != "admin":
                self._keep_an_admin(users, user)
            if user.get("pin") and role_at_least(role, "manager") and user.get("pin_digits", 0) < LONG_PIN:
                raise ValueError("%s's PIN is too short for a %s: set one of at least %d digits or remove it, then change the "
                                 "role." % (user["name"], role, LONG_PIN))
            user["role"] = role
            _save(self.path, users)
        return user["name"]

    def delete(self, name):
        with self.lock:
            users = self._all()
            user = self._find(users, name)
            if not user:
                raise ValueError("There is no account named %s." % name)
            if len(users) > 1:   # the last account may go: without any, home is open and nobody signs in
                self._keep_an_admin(users, user)
            users.remove(user)
            _save(self.path, users)
        return user["name"]

    def _store_pin(self, name, pin, digits=0):
        with self.lock:
            users = self._all()
            user = self._find(users, name)
            if not user:
                raise ValueError("There is no account named %s." % name)
            if pin and digits < LONG_PIN and role_at_least(self._role(user), "manager"):
                raise ValueError("A PIN of a manager or an admin is %d to 8 digits." % LONG_PIN)
            user["pin"], user["pin_digits"] = pin, digits   # the length, for a later role change (set_role)
            _save(self.path, users)
        return user["name"]

    def set_pin(self, name, pin):
        """The profile's PIN, asked for when a device switches to it. It never signs in to coax."""
        if not isinstance(pin, str) or not re.fullmatch("[0-9]{4,8}", pin):
            raise ValueError("A PIN is 4 to 8 digits.")
        return self._store_pin(name, hash_password(pin), len(pin))

    def clear_pin(self, name):
        return self._store_pin(name, None)

    def check_pin(self, name, pin):
        """True when the account has a PIN and this is it."""
        user = self._find(self._all(), name)
        return bool(user and isinstance(pin, str)) and verify_password(pin, user.get("pin"))

    def pin_mark(self, name):
        """What a device keeps of the PIN it was opened with: another one once the PIN changes, None without a PIN."""
        user = self._find(self._all(), name)
        pin = user.get("pin") if user else None
        return hashlib.sha256(pin.encode("utf-8")).hexdigest() if pin else None

    def apps(self):
        """Names of the accounts that have an app password."""
        return [u["name"] for u in self._all() if u.get("app")]

    def new_app_password(self, name):
        """A new random app password for the account (it replaces the old one), returned once. For IPTV apps
        (Xtream Codes) away from home: it plays channels and reads the guide, never signs in to coax. Random and
        long, so a fast hash is safe to store and to check on every request."""
        password = "".join(secrets.choice(APP_ALPHABET) for _ in range(APP_LENGTH))
        with self.lock:
            users = self._all()
            user = self._find(users, name)
            if not user:
                raise ValueError("There is no account named %s." % name)
            user["app"] = hashlib.sha256(password.encode("utf-8")).hexdigest()
            _save(self.path, users)
        return password

    def revoke_app_password(self, name):
        with self.lock:
            users = self._all()
            user = self._find(users, name)
            if not user:
                raise ValueError("There is no account named %s." % name)
            user.pop("app", None)
            _save(self.path, users)
        return user["name"]

    def check_app(self, name, password):
        """The stored name when password is the account's app password, else None."""
        user = self._find(self._all(), name)
        got = hashlib.sha256(str(password or "").encode("utf-8")).hexdigest()
        return user["name"] if user and user.get("app") and hmac.compare_digest(got, user["app"]) else None

    def check(self, name, password):
        """The account's stored name when the password is right, else None."""
        user = self._find(self._all(), name)
        ok = verify_password(str(password or ""), user["hash"] if user else _DUMMY)
        return user["name"] if user and ok else None

    def find_name(self, name):
        user = self._find(self._all(), name)
        return user["name"] if user else None

    def login(self, name, password, create):
        """(stored name, create(name)) when the password is right, else (None, None). The slow check runs outside
        the lock; the session is made under it only if the password is still the one checked, so a password change
        or delete that lands meanwhile leaves no session behind."""
        user = self._find(self._all(), name)
        if not verify_password(str(password or ""), user["hash"] if user else _DUMMY) or not user:
            return None, None
        with self.lock:
            now = self._find(self._all(), user["name"])
            if not now or now["hash"] != user["hash"]:
                return None, None
            return now["name"], create(now["name"])


class Sessions:
    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "sessions.json")
        self.lock = threading.Lock()
        data = _load(self.path, {})
        self.items = data if isinstance(data, dict) else {}

    @staticmethod
    def _key(token):
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def _expired(self, item, now):
        return now - item.get("used", 0) > SESSION_DAYS * 86400

    def _save(self):
        self._keep(self.items)

    def _keep(self, items):
        """Drop every other session: saved first, as in Devices._keep."""
        now = time.time()
        kept = {k: v for k, v in items.items() if not self._expired(v, now)}
        _save(self.path, kept)
        self.items = kept

    def create(self, user):
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self.lock:
            self.items[self._key(token)] = {"user": user, "created": now, "used": now}
            self._save()
        return token

    def user_for(self, token):
        if not token:
            return None
        key, now = self._key(token), time.time()
        with self.lock:
            item = self.items.get(key)
            if not item or self._expired(item, now):
                return None
            if now - item.get("used", 0) > TOUCH_EVERY:
                item["used"] = now
                self._save()
            return item["user"]

    def end(self, token):
        with self.lock:
            if token and self._key(token) in self.items:
                self._keep({k: v for k, v in self.items.items() if k != self._key(token)})

    def end_user(self, name):
        key = str(name or "").casefold()
        with self.lock:
            self._keep({k: v for k, v in self.items.items() if str(v.get("user", "")).casefold() != key})


class Devices:
    """Bearer tokens, one per device: stored as their SHA-256, ended by a revoke, with the account, or after
    DEVICE_DAYS unused."""

    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "devices.json")
        self.lock = threading.Lock()
        data, now = _load(self.path, {}), time.time()
        self.items = {k: v for k, v in data.items() if isinstance(v, dict) and v.get("id") and v.get("cap") in ROLES
                      and now - v.get("used", 0) <= DEVICE_DAYS * 86400} if isinstance(data, dict) else {}

    @staticmethod
    def _name(name):
        name = str(name or "").strip()
        if not name or len(name) > 64:
            raise ValueError("A device name needs 1 to 64 characters.")
        return name

    def check(self, name, kind):
        """The name as it is stored. ValueError when a device cannot have this name or kind."""
        if kind not in DEVICE_KINDS:
            raise ValueError("A device kind is one of %s." % ", ".join(DEVICE_KINDS))
        return self._name(name)

    def _find(self, device_id):
        return next((k for k, v in self.items.items() if v["id"] == device_id), None)

    def create(self, user, name, kind, cap, linked_by=None, pin=None, top=None):
        """(device id, token). The token is returned this once. linked_by: the account it ends with too, user's own by
        default. pin: as for set_user; top: the most it can do while that PIN lifts it, None for its account's role."""
        name = self.check(name, kind)
        Users._check_role(cap)
        token, device_id, now = secrets.token_urlsafe(32), secrets.token_hex(8), time.time()
        with self.lock:
            # linked_by: the account it was signed in with (for a TV linked by a device, that device's). "user" is the
            # profile it is on now.
            self.items[Sessions._key(token)] = {"id": device_id, "user": user, "linked_by": linked_by or user, "name": name,
                                                "kind": kind, "cap": cap, "pin": pin, "top": top, "created": now, "used": now}
            _save(self.path, self.items)
        return device_id, token

    def lookup(self, token):
        """The token's device ({"id", "user", "name", "kind", "cap", "linked_by", "pin", "top"}), or None."""
        now = time.time()
        with self.lock:
            item = self.items.get(Sessions._key(token))
            if not item or now - item["used"] > DEVICE_DAYS * 86400:
                return None
            if now - item["used"] > TOUCH_EVERY:
                item["used"] = now
                _save(self.path, self.items)
            return dict({k: item[k] for k in ("id", "user", "name", "kind", "cap")},
                        linked_by=item.get("linked_by") or item["user"], pin=item.get("pin"), top=item.get("top"))

    def list(self, user=None):
        """Every device, or one account's. Never a token or its hash."""
        with self.lock:
            return [{k: v[k] for k in v if k not in ("linked_by", "pin", "top")} for v in self.items.values()
                    if user is None or v["user"].casefold() == user.casefold()]

    def _set(self, device_id, **fields):
        """True when there is such a device."""
        with self.lock:
            found = self._find(device_id)
            if found:
                self.items[found].update(fields)
                _save(self.path, self.items)
            return bool(found)

    def set_user(self, device_id, user, pin=None):
        """pin: Users.pin_mark() of the PIN the profile was opened with. While it is the profile's, the cap does not hold."""
        return self._set(device_id, user=user, pin=pin, top=None)

    def rename(self, device_id, name):
        return self._set(device_id, name=self._name(name))

    def _keep(self, kept):
        """Drop every other device: saved first, so one that could not be dropped on disk can be dropped again."""
        _save(self.path, kept)
        self.items = kept

    def revoke(self, device_id):
        """True when there was such a device."""
        with self.lock:
            found = self._find(device_id)
            if found:
                self._keep({k: v for k, v in self.items.items() if k != found})
            return bool(found)

    def end_user(self, name):
        """End the devices on this account, and those signed in with it that are on another profile now."""
        key = str(name or "").casefold()
        with self.lock:
            kept = {k: v for k, v in self.items.items()
                    if key not in (v["user"].casefold(), str(v.get("linked_by") or "").casefold())}
            if len(kept) != len(self.items):
                self._keep(kept)


class Links:
    """TVs waiting to be linked, in memory only: a restart drops them. The TV shows the user code and keeps the device
    code, which is what collects the token once somebody signed in has typed the user code."""

    def __init__(self):
        self.lock = threading.Lock()
        self.items = {}   # {device code: link}; an approved link has a "user", a "cap" and a "linked_by"

    def _live(self):
        now = time.monotonic()
        self.items = {k: v for k, v in self.items.items() if now - v["started"] < LINK_SECONDS}
        return self.items

    def start(self, name, kind, address):
        """What the TV needs, or None while LINK_EACH of its address or LINK_MAX in all wait: a new link never pushes out
        another, and a few addresses cannot keep every place taken."""
        now, address = time.monotonic(), FailLimit.key(address)
        with self.lock:
            items = self._live()
            waiting = [v["address"] for v in items.values() if "user" not in v]
            if len(waiting) >= LINK_MAX or waiting.count(address) >= LINK_EACH:
                return None
            taken, code = {v["code"] for v in items.values()}, None
            while code is None or code in taken:
                code = "".join(secrets.choice(APP_ALPHABET) for _ in range(LINK_LENGTH))
            device_code = secrets.token_urlsafe(32)
            items[device_code] = {"code": code, "name": name, "kind": kind, "started": now, "polled": None,
                                  "address": address}
        return {"device_code": device_code, "user_code": code, "expires_in": LINK_SECONDS, "interval": LINK_POLL}

    def approve(self, user_code, user, cap, linked_by=None, still=lambda: True, pin=None, top=None):
        """The device's (name, kind), or None when no waiting link has this code. A code works once. linked_by, pin and
        top: as for Devices.create. still(): whether the approver is still signed in, asked under the lock, so an approval that a
        sign-out overtook links nothing."""
        code = re.sub(r"[\s-]", "", user_code).lower() if isinstance(user_code, str) else ""
        with self.lock:
            link = next((v for v in self._live().values() if v["code"] == code and "user" not in v), None)
            if not link or not still():
                return None
            link.update(user=user, cap=cap, linked_by=linked_by or user, pin=pin, top=top)
            return link["name"], link["kind"]

    def poll(self, device_code, create):
        """"pending", "slow_down", "expired" (an unknown code too), or once create(user, name, kind, cap, linked_by, pin, top).
        create runs under the lock, so end_user() either drops the link before it or finds its device after it."""
        now = time.monotonic()
        with self.lock:
            link = self._live().get(device_code) if isinstance(device_code, str) else None
            if not link:
                return "expired"
            if link["polled"] is not None and now - link["polled"] < LINK_POLL:
                return "slow_down"
            link["polled"] = now
            if "user" not in link:
                return "pending"
            made = create(link["user"], link["name"], link["kind"], link["cap"], link["linked_by"],
                          link["pin"], link["top"])
            del self.items[device_code]
            return made

    def end_user(self, name):
        """Drop what the account approved and no TV has collected yet."""
        key = str(name or "").casefold()
        with self.lock:
            self.items = {k: v for k, v in self.items.items() if "user" not in v or key not in (
                v["user"].casefold(), v["linked_by"].casefold())}


class FailLimit:
    def __init__(self):
        self.lock = threading.Lock()
        self.fails = {}   # {ip: [monotonic times]}

    def _recent(self, ip, now):
        times = [t for t in self.fails.get(ip, []) if now - t < FAIL_WINDOW]
        if times:
            self.fails[ip] = times
        else:
            self.fails.pop(ip, None)
        return times

    @staticmethod
    def key(ip):
        """One IPv6 client owns a whole /64, so its addresses count as one."""
        try:
            addr = ipaddress.ip_address(str(ip))
        except ValueError:
            return str(ip)
        if addr.version == 6:
            if addr.ipv4_mapped:
                return str(addr.ipv4_mapped)
            return str(ipaddress.ip_network("%s/64" % addr, strict=False))
        return str(addr)

    def blocked(self, ip):
        ip = self.key(ip)
        with self.lock:
            return len(self._recent(ip, time.monotonic())) >= FAIL_LIMIT

    def attempt(self, ip):
        """Check and count one try in one step, so parallel tries cannot pass the limit together."""
        key, now = self.key(ip), time.monotonic()
        with self.lock:
            times = self._recent(key, now)
            if len(times) >= FAIL_LIMIT:
                return False
            if len(self.fails) > 4096:   # many addresses: forget the stale ones so memory stays bounded
                self.fails = {k: v for k, v in self.fails.items() if now - v[-1] < FAIL_WINDOW}
            self.fails[key] = times + [now]
        return True

    def reserve(self, ip):
        """Count one try before a slow check (like attempt), so parallel tries cannot pass the
        limit together; refund() gives exactly this try back on success/next. True when allowed."""
        key, now = self.key(ip), time.monotonic()
        with self.lock:
            times = self._recent(key, now)
            if len(times) >= FAIL_LIMIT:
                return False
            if len(self.fails) > 4096:
                self.fails = {k: v for k, v in self.fails.items() if now - v[-1] < FAIL_WINDOW}
            self.fails[key] = times + [now]
        return True

    def refund(self, ip):
        """Give back one reserved try (a successful check whose reserved count should not stand)."""
        key = self.key(ip)
        with self.lock:
            times = self.fails.get(key) or []
            if times:
                times.pop()
                if times:
                    self.fails[key] = times
                else:
                    self.fails.pop(key, None)

    def failed(self, ip):
        ip = self.key(ip)
        now = time.monotonic()
        with self.lock:
            if len(self.fails) > 4096:   # many addresses: forget the stale ones so memory stays bounded
                self.fails = {k: v for k, v in self.fails.items() if now - v[-1] < FAIL_WINDOW}
            self.fails[ip] = self._recent(ip, now) + [now]

    def clear(self, ip):
        ip = self.key(ip)
        with self.lock:
            self.fails.pop(ip, None)
