"""Sign-in: accounts, sessions, device tokens and a limit on failed sign-ins.

Local means the connecting address is loopback, a private LAN range or Tailscale's 100.64.0.0/10; no header is
ever read to decide it. Accounts are kept in /data/users.json, sessions in /data/sessions.json and devices in
/data/devices.json (all 0600), outside config.json. Backups hold users.json, never sessions or devices, and a restore
never replaces a server's own accounts (app/snapshots.py).
"""
import base64
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import threading
import time

from app.config import atomic_write

log = logging.getLogger("coax.auth")

LOCAL_NETS = [ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "::1/128", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16",
    "fc00::/7", "fe80::/10", "100.64.0.0/10")]
SESSION_DAYS = 30
DEVICE_DAYS = 180   # a device unused this long is refused, and dropped at the next start
DEVICE_MAX = 50   # of one user: a sign-in past it ends the user's device that was used longest ago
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


def profile_role(user_role, profile):
    """What a profile (None: no profile) lets its user be: its ceiling, and only the main one a manager or an admin."""
    if profile is None:
        return user_role
    out = lower_role(user_role, profile["role"]) if profile.get("role") else user_role
    return out if profile.get("owner") else lower_role(out, "recorder")


MAX_PROFILES = 10    # per user, the main profile included
MAX_IDS = 5000       # channels in one add or cut list


class Users:
    def __init__(self, data_dir, home_admin=lambda: True):
        """home_admin: access.home_device_admin, which gives a default user made here the role migrate() would."""
        self.home_admin = home_admin
        self.path = os.path.join(data_dir, "users.json")
        self.lock = threading.Lock()

    def _all(self):
        """Every user, the default one included (it has no password)."""
        data = _load(self.path, [])
        return [u for u in data if isinstance(u, dict) and u.get("name")
                and (u.get("hash") or u.get("default"))] if isinstance(data, list) else []

    def _accounts(self):
        """The users that can sign in: every one but the default user."""
        return [u for u in self._all() if not u.get("default")]

    def _find(self, users, key):
        """The user with this id, else with this name whatever the case."""
        key = str(key or "").strip()
        found = next((u for u in users if key and u.get("id") == key), None)
        return found or next((u for u in users if u["name"].casefold() == key.casefold()), None)

    def _need(self, users, key):
        user = self._find(users, key)
        if not user:
            raise ValueError("There is no account named %s." % key)
        return user

    @staticmethod
    def _new_id(prefix, taken):
        while True:
            new = prefix + secrets.token_hex(4)
            if new not in taken:
                return new

    @staticmethod
    def _new_profile(pid, name, owner=False):
        return {"id": pid, "name": name, "owner": owner, "role": None, "cut": []}

    def _profiles(self, user):
        """The user's profiles. A record from before profiles has one, its owner, holding the user's PIN."""
        if not user.get("profiles"):
            owner = self._new_profile(None, user["name"], True)
            owner.update(pin=user.pop("pin", None), pin_digits=user.pop("pin_digits", 0))
            user["profiles"] = [owner]
        return user["profiles"]

    def _find_profile(self, user, pid):
        """The profile with this id, the owner profile for None, else None."""
        return next((p for p in self._profiles(user) if (p.get("owner") if pid is None else p.get("id") == pid)), None)

    def _need_profile(self, user, pid):
        profile = self._find_profile(user, pid)
        if not profile:
            raise ValueError("There is no such profile.")
        return profile

    def list(self):
        return [u["name"] for u in self._accounts()]

    @staticmethod
    def _role(user):
        return user.get("role", "admin")   # accounts from before roles have none

    def role(self, key):
        """The account's role, or None when there is no such account."""
        user = self._find(self._all(), key)
        return self._role(user) if user else None

    @staticmethod
    def _shape_profile(profile, user_role):
        # A role is reported only when it is below the user's: a ceiling kept through a demotion limits nothing then.
        role = profile_role(user_role, profile) if user_role in ROLES else None
        below = role and not role_at_least(role, user_role)
        return {"id": profile.get("id"), "name": profile["name"], "owner": bool(profile.get("owner")),
                "pin": bool(profile.get("pin")), "role": role if below else None, "cut": list(profile.get("cut") or [])}

    def _shape(self, user):
        """What callers see of a user: never a hash. pin: the owner profile has one."""
        profiles = [self._shape_profile(p, self._role(user)) for p in self._profiles(user)]
        grants = user.get("grants") or {}
        return {"id": self._id(user), "name": user["name"], "role": self._role(user), "email": user.get("email") or "",
                "default": bool(user.get("default")), "blocked": bool(user.get("blocked")), "app": bool(user.get("app")),
                "pin": any(p["pin"] for p in profiles if p["owner"]),
                "grants": {"lineups": grants.get("lineups", "all"), "add": list(grants.get("add") or []),
                           "cut": list(grants.get("cut") or [])},
                "profiles": profiles}

    @staticmethod
    def _id(user):
        """A record from before ids (a migration that failed) goes by its name, so no two users are ever both None and
        the next start's migration still finds what was stored."""
        return user.get("id") or user["name"]

    def get(self, key):
        user = self._find(self._all(), key)
        return self._shape(user) if user else None

    def detail(self):
        return [self._shape(u) for u in sorted(self._all(), key=lambda u: not u.get("default"))]

    def id_of(self, key):
        user = self._find(self._all(), key)
        return self._id(user) if user else None

    def profile(self, key, pid):
        """The profile, the owner profile when pid is None or unknown, None without such a user."""
        user = self._find(self._all(), key)
        if not user:
            return None
        return self._shape_profile(self._find_profile(user, pid) or self._find_profile(user, None), self._role(user))

    def _new_user(self, users, name, role, **extra):
        ids = {u.get("id") for u in users}
        pids = {p.get("id") for u in users for p in u.get("profiles") or []}
        return dict({"id": self._new_id("u_", ids), "name": name, "role": role, "default": False, "blocked": False,
                     "grants": {"lineups": "all", "add": [], "cut": []},
                     "profiles": [self._new_profile(self._new_id("p_", pids), name, True)]}, **extra)

    def _new_default(self, users, role):
        name, n = "default", 1
        while self._find(users, name):   # an account already has the name
            n += 1
            name = "default %d" % n
        user = self._new_user(users, name, role, default=True)
        user["profiles"][0]["name"] = "default"
        return user

    def default(self):
        """The user that requests at home without a sign-in belong to, made the first time it is asked for."""
        with self.lock:
            users = self._all()
            user = next((u for u in users if u.get("default")), None)
            if not user:
                if not any(not u.get("default") for u in users) and not self.none_made():
                    raise ValueError(UNREADABLE)
                user = self._new_default(users, "admin" if self.home_admin() else "viewer")
                users.append(user)
                _save(self.path, users)
        return self._shape(user)

    @staticmethod
    def _check_role(role):
        if role not in ROLES:
            raise ValueError("A role is one of %s." % ", ".join(ROLES))

    def _keep_an_admin(self, users, user):
        """Called before user is deleted, blocked or loses the admin role."""
        if [u for u in users if self._role(u) == "admin" and not u.get("default") and not u.get("blocked")] == [user]:
            raise ValueError("%s is the only admin: make another account an admin first." % user["name"])

    def empty(self):
        return not self._accounts()

    def none_made(self):
        """True when no account was ever made or the file is gone. False for one that cannot be read, which empty() calls
        empty too."""
        try:
            with open(self.path) as handle:
                data = json.load(handle)
            return isinstance(data, list) and all(isinstance(u, dict) and u.get("default") is True for u in data)
        except FileNotFoundError:
            return True
        except (OSError, ValueError):
            return False

    @staticmethod
    def _check_password(password):
        if not isinstance(password, str) or len(password) < MIN_PASSWORD:
            raise ValueError("Passwords need at least %d characters." % MIN_PASSWORD)

    @staticmethod
    def _check_name(name, what="user"):
        name = name.strip() if isinstance(name, str) else ""
        if not name or len(name) > 64:
            raise ValueError("A %s name needs 1 to 64 characters." % what)
        return name

    def _check_free(self, users, name, user=None):
        """Refuses a name that another user has, as a name or as an id (in any case, so a lookup is never unsure)."""
        key = name.casefold()
        if any(u is not user and key in (u["name"].casefold(), u.get("id")) for u in users):
            raise ValueError("There is already an account named %s." % name)

    def add(self, name, password, role="admin", grants=None, email=None):
        """Returns the stored name. grants and email go in with the first write, so the account is never wider."""
        extra = {}
        if grants is not None:
            extra["grants"] = self._clean_grants(grants)
        if email:
            extra["email"] = self._check_email(email)
        name = self._check_name(name)
        self._check_password(password)
        self._check_role(role)
        with self.lock:
            users = self._all()
            first = not any(not u.get("default") for u in users)
            if first and not self.none_made():
                raise ValueError(UNREADABLE)   # saving would replace every account in it
            self._check_free(users, name)
            if first and role != "admin":
                raise ValueError("The first account must be an admin.")
            users.append(self._new_user(users, name, role, hash=hash_password(password), **extra))
            _save(self.path, users)
        return name

    def update(self, key, **fields):
        """Change any of name, role, grants, blocked and password, all or nothing. Other fields are ignored. A blocked
        user cannot sign in; nothing is deleted. Returns the stored name."""
        name = self._check_name(fields["name"]) if "name" in fields else None
        if "role" in fields:
            self._check_role(fields["role"])
        if "grants" in fields:
            grants, deltas = self._clean_grants(fields["grants"]), self._clean_deltas(fields["grants"], ("cut", "add"))
        if "blocked" in fields and not isinstance(fields["blocked"], bool):   # "false" must not block
            raise ValueError("Blocked is true or false.")
        if "password" in fields:
            self._check_password(fields["password"])
            fresh = hash_password(fields["password"])
        with self.lock:
            users = self._all()
            user = self._need(users, key)
            if "password" in fields and user.get("default"):
                raise ValueError("The default user cannot sign in, so it has no password.")
            if fields.get("blocked") and user.get("default"):
                raise ValueError("The default user cannot be blocked.")
            if fields.get("blocked") or fields.get("role", "admin") != "admin":
                self._keep_an_admin(users, user)
            if name is not None and name != user["name"]:
                if not user.get("id"):   # what is stored under its name would be orphaned, or go to a later namesake
                    raise ValueError("Restart coax before renaming this account.")
                self._check_free(users, name, user)
                user["name"] = name
            if "role" in fields:
                for profile in self._profiles(user):   # a ceiling stays, so a later promotion does not lift it
                    self._check_pin_length(profile, profile_role(fields["role"], profile))
                user["role"] = fields["role"]
            if "grants" in fields:
                if deltas:   # onto what is stored now: a page's older copy must not undo another change
                    held = dict({"lineups": "all", "add": [], "cut": []}, **(user.get("grants") or {}))
                    held.update((k, v) for k, v in grants.items() if k in fields["grants"])
                    grants = dict(held, **{k: self._delta(held[k], *v) for k, v in deltas.items()})
                user["grants"] = grants
            if "blocked" in fields:
                user["blocked"] = fields["blocked"]
            if "password" in fields:
                user["hash"] = fresh
            _save(self.path, users)
        return user["name"]

    def _clean_grants(self, grants):
        lineups = grants.get("lineups") if isinstance(grants, dict) else None
        if lineups is None and not (isinstance(grants, dict) and "lineups" not in grants and any(
                k in grants for k in ("cut_add", "cut_remove", "add_add", "add_remove"))):
            # never read as "all": that would widen what the user sees
            raise ValueError("Grants need the lineups: all, or a list.")
        return {"lineups": lineups if lineups in (None, "all") else self._ids(lineups),
                "add": self._ids(grants.get("add", [])), "cut": self._ids(grants.get("cut", []))}

    def _clean_deltas(self, fields, names):
        """{name: (ids to add, ids to remove)} for each of names that has a <name>_add or <name>_remove."""
        return {n: (self._ids(fields.get(n + "_add", [])), self._ids(fields.get(n + "_remove", [])))
                for n in names if n + "_add" in fields or n + "_remove" in fields}

    @staticmethod
    def _delta(held, add, remove):
        remove = set(remove)
        out = [i for i in dict.fromkeys([*held, *add]) if i not in remove]
        if len(out) > MAX_IDS and len(out) > len(held):   # deltas add up: without a limit any profile grows the file
            raise ValueError("A list holds at most %d channels." % MAX_IDS)
        return out

    def drop_lineup(self, lineup_id):
        """Takes a lineup being deleted out of every user's grants, in one save: a later one of the same name must not
        be theirs. ValueError when users.json cannot be read."""
        with self.lock:
            users = self._all()
            if not users and not self.none_made():
                raise ValueError(UNREADABLE)
            changed = False
            for user in users:
                lineups = (user.get("grants") or {}).get("lineups")
                if isinstance(lineups, list) and lineup_id in lineups:
                    user["grants"]["lineups"] = [i for i in lineups if i != lineup_id]
                    changed = True
            if changed:
                _save(self.path, users)

    @staticmethod
    def _ids(value):
        if not isinstance(value, list) or not all(isinstance(v, str) and len(v) <= 128 for v in value):
            raise ValueError("A list of ids is expected.")
        value = list(dict.fromkeys(value))
        if len(value) > MAX_IDS:
            raise ValueError("A list holds at most %d channels." % MAX_IDS)
        return value

    def add_profile(self, key, name):
        name = self._check_name(name, "profile")
        with self.lock:
            users = self._all()
            user = self._need(users, key)
            profiles = self._profiles(user)
            if len(profiles) >= MAX_PROFILES:
                raise ValueError("A user can have up to %d profiles." % MAX_PROFILES)
            self._check_profile_name(profiles, name)
            pid = self._new_id("p_", {p.get("id") for u in users for p in u.get("profiles") or []})
            profiles.append(self._new_profile(pid, name))
            _save(self.path, users)
        return pid

    @staticmethod
    def _check_profile_name(profiles, name, profile=None):
        if any(p is not profile and p["name"].casefold() == name.casefold() for p in profiles):
            raise ValueError("There is already a profile named %s." % name)

    def set_profile(self, key, pid, **fields):
        """Change any of name, role (a ceiling below the user's role, or None), cut (the whole list, or cut_add and
        cut_remove onto the stored one) and pin (None clears it), all or nothing. Other fields are ignored."""
        deltas = self._clean_deltas(fields, ("cut",))
        pin, digits = fields.get("pin"), 0
        if pin is not None:
            self._check_pin_format(pin)
            pin, digits = hash_password(pin), len(pin)
        with self.lock:
            users = self._all()
            user = self._need(users, key)
            profile = self._need_profile(user, pid)
            if "name" in fields:
                name = self._check_name(fields["name"], "profile")
                self._check_profile_name(self._profiles(user), name, profile)
                profile["name"] = name
            if "cut" in fields:
                profile["cut"] = self._ids(fields["cut"])
            if deltas:
                profile["cut"] = self._delta(profile.get("cut") or [], *deltas["cut"])
            if "pin" in fields:   # before the role: the length is judged on what both end up as
                profile["pin"], profile["pin_digits"] = pin, digits
            if "role" in fields:
                role = fields["role"]
                if role is not None:
                    self._check_role(role)
                    if profile.get("owner"):
                        raise ValueError("The main profile always has the account's role.")
                    if role_at_least(role, self._role(user)):
                        raise ValueError("A profile's role is below the account's role.")
                profile["role"] = role
            if pin:
                self._check_pin_digits(digits, profile_role(self._role(user), profile))
            _save(self.path, users)

    def _marked(self, users, key, pid):
        """The profile that holds favorites; one without an id goes by its user's id."""
        user = self._need(users, key)
        return self._need_profile(user, None if pid == self._id(user) else pid)

    @staticmethod
    def _stars(profile):
        """What is good of the stored list: a damaged file must not fail every ask. A change then repairs it."""
        held = profile.get("favorites")
        return [i for i in held if isinstance(i, str) and re.fullmatch(r"[0-9]{1,128}", i)] \
            if isinstance(held, list) else []

    def favorites(self, key, pid):
        return self._stars(self._marked(self._all(), key, pid))

    def change_favorites(self, key, pid, add, remove):
        """Onto the stored list, so two devices never undo each other. Returns the new list."""
        add, remove = self._ids(add), self._ids(remove)
        with self.lock:
            users = self._all()
            profile = self._marked(users, key, pid)
            profile["favorites"] = self._delta(self._stars(profile), add, remove)
            _save(self.path, users)
        return list(profile["favorites"])

    def delete_profile(self, key, pid):
        with self.lock:
            users = self._all()
            user = self._need(users, key)
            profile = self._need_profile(user, pid)
            if profile.get("owner"):
                raise ValueError("The main profile cannot be deleted.")
            self._profiles(user).remove(profile)
            _save(self.path, users)

    @staticmethod
    def _check_pin_length(profile, role):
        """Called before the profile gets this effective role."""
        if profile.get("pin") and role_at_least(role, "manager") and profile.get("pin_digits", 0) < LONG_PIN:
            raise ValueError("%s's PIN is too short for a %s: set one of at least %d digits or remove it, then change the "
                             "role." % (profile["name"], role, LONG_PIN))

    def change_password(self, name, current, password, revoke):
        """The stored name once changed, None when current is not the password. As in login, the slow check runs
        outside the lock and counts only while the password is still the one checked. revoke signs the others out before
        the new one is saved and again after, for a sign-in that landed in between. If either fails, the current password
        still works for another try."""
        self._check_password(password)
        user = self._find(self._all(), name)
        if not user or not verify_password(str(current or ""), user.get("hash")):
            return None
        fresh = hash_password(password)
        revoke()
        stored = self._replace_hash(name, user["hash"], fresh)
        if not stored:
            return None
        try:
            revoke()
        except Exception:
            self._replace_hash(name, fresh, user["hash"])
            raise
        return stored

    def _replace_hash(self, name, old, new):
        """The stored name, or None when the password is no longer old."""
        with self.lock:
            users = self._all()
            user = self._find(users, name)
            if not user or user.get("hash") != old:
                return None
            user["hash"] = new
            _save(self.path, users)
        return user["name"]

    def email(self, name):
        user = self._find(self._all(), name)
        return (user.get("email") or "") if user else ""

    @staticmethod
    def _check_email(email):
        """The address without surrounding spaces; empty is none. One recipient: no list or display-name characters."""
        if not isinstance(email, str):
            raise ValueError("An email address is text.")
        email = email.strip()
        if email and (len(email) > 254 or not email.isprintable() or not re.fullmatch(r'[^@\s,;:<>()"]+@[^@\s,;:<>()"]+', email)):
            raise ValueError("That is not an email address.")
        return email

    def set_email(self, name, email):
        """Contact information only: nobody signs in with it. Empty removes it."""
        email = self._check_email(email)
        with self.lock:
            users = self._all()
            user = self._need(users, name)
            user["email"] = email
            _save(self.path, users)
        return email

    def set_role(self, name, role):
        return self.update(name, role=role)

    def delete(self, name):
        with self.lock:
            users = self._all()
            user = self._need(users, name)
            if user.get("default"):
                raise ValueError("The default user cannot be deleted.")
            if sum(not u.get("default") for u in users) > 1:   # the last account may go: without any, home is open
                self._keep_an_admin(users, user)
            users.remove(user)
            _save(self.path, users)
        return user["name"]

    @staticmethod
    def _check_pin_format(pin):
        if not isinstance(pin, str) or not re.fullmatch("[0-9]{4,8}", pin):
            raise ValueError("A PIN is 4 to 8 digits.")

    @staticmethod
    def _check_pin_digits(digits, role):
        if digits < LONG_PIN and role_at_least(role, "manager"):
            raise ValueError("A PIN of a manager or an admin is %d to 8 digits." % LONG_PIN)

    def _store_pin(self, name, pid, pin, digits=0):
        with self.lock:
            users = self._all()
            user = self._need(users, name)
            profile = self._need_profile(user, pid)
            if pin:
                self._check_pin_digits(digits, profile_role(self._role(user), profile))
            profile["pin"], profile["pin_digits"] = pin, digits   # the length, for a later role change
            _save(self.path, users)
        return user["name"]

    def set_pin(self, name, pin, profile=None):
        """The profile's PIN (the owner profile's without one named), asked for when a device switches to it. It never
        signs in to coax."""
        self._check_pin_format(pin)
        return self._store_pin(name, profile, hash_password(pin), len(pin))

    def clear_pin(self, name, profile=None):
        return self._store_pin(name, profile, None)

    def _pin_of(self, name, pid):
        user = self._find(self._all(), name)
        found = self._find_profile(user, pid) if user else None
        return found.get("pin") if found else None

    def check_pin(self, name, pin, profile=None):
        """True when the profile has a PIN and this is it."""
        return isinstance(pin, str) and verify_password(pin, self._pin_of(name, profile))

    def pin_mark(self, name, profile=None):
        """What a device keeps of the PIN it was opened with: another one once the PIN changes, None without a PIN."""
        pin = self._pin_of(name, profile)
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
            user = self._need(users, name)
            if user.get("default"):
                raise ValueError("The default user cannot sign in, so it has no app password.")
            user["app"] = hashlib.sha256(password.encode("utf-8")).hexdigest()
            _save(self.path, users)
        return password

    def revoke_app_password(self, name):
        with self.lock:
            users = self._all()
            user = self._need(users, name)
            user.pop("app", None)
            _save(self.path, users)
        return user["name"]

    def check_app(self, name, password):
        """The stored name when password is the account's app password, else None."""
        user = self._find(self._all(), name)
        got = hashlib.sha256(str(password or "").encode("utf-8")).hexdigest()
        ok = user and not user.get("blocked") and user.get("app") and hmac.compare_digest(got, user["app"])
        return user["name"] if ok else None

    def _verify(self, name, password):
        """The user when the password is right and it may sign in, else None. Always costs one scrypt."""
        user = self._find(self._all(), name)
        ok = verify_password(str(password or ""), (user or {}).get("hash") or _DUMMY)
        return user if ok and user and user.get("hash") and not user.get("blocked") else None

    def check(self, name, password):
        """The account's stored name when the password is right, else None."""
        user = self._verify(name, password)
        return user["name"] if user else None

    def find_name(self, name):
        user = self._find(self._all(), name)
        return user["name"] if user else None

    def login(self, name, password, create):
        """(stored name, create(name)) when the password is right, else (None, None). The slow check runs outside
        the lock; the session is made under it only if the password is still the one checked, so a password change,
        block or delete that lands meanwhile leaves no session behind."""
        user = self._verify(name, password)
        if not user:
            return None, None
        with self.lock:
            now = self._find(self._all(), user["name"])
            if not now or now.get("hash") != user["hash"] or now.get("blocked"):
                return None, None
            return now["name"], create(now["name"])


def migrate(data_dir, home_admin, reown=None, defer=False):
    """Rewrites files from before users had ids and a default user, before the server listens. True when it changed
    anything.

    users-migrating.json keeps the ids until users.json is saved, so a run cut short finishes with the same ones.
    Then reown_pending() moves what else is keyed by account name; with defer the caller does that, later."""
    obj = Users(data_dir)
    marker = os.path.join(data_dir, "users-migrating.json")
    users = obj._all()
    if not users and not obj.none_made():
        return False   # an unreadable users.json: going on would drop every device
    kept = _load(marker, None)
    rewrite = (not any(u.get("default") for u in users) or any(not u.get("id") for u in users)
               or bool(kept) and not kept.get("saved"))   # cut short: the ids in the map may not be the ones in use
    if rewrite:
        _rewrite(obj, users, marker, home_admin)
    moved = False if defer else reown_pending(data_dir, reown)
    return rewrite or moved


def reown_later(data_dir, mapping):
    """Adds old id: new id pairs to what reown_pending() still has to move."""
    marker = os.path.join(data_dir, "users-migrating.json")
    kept = _load(marker, {})
    pending = {k: mapping.get(v, v) for k, v in kept.get("reown", {}).items()}   # reown does one lookup, no chains
    # Two swaps leave an id mapped to itself, which would be rewritten at every start: the map is kept for good.
    _save(marker, dict(kept, saved=True, reown={k: v for k, v in dict(pending, **mapping).items() if k != v}))


def reown_pending(data_dir, reown=None):
    """reown(mapping): {name casefolded, "" for no sign-in: user id}, true when it moved something, which this answers.
    The map stays for good: a recordings share mounted later can still hold recordings under names."""
    kept = _load(os.path.join(data_dir, "users-migrating.json"), {})
    mapping = kept.get("reown")
    # Until users.json is saved the ids in the map are nobody's.
    return bool(mapping and kept.get("saved") and reown and reown(mapping))


def _rewrite(obj, users, marker, home_admin):
    """users.json, devices.json and sessions.json in the new shape, users.json last."""
    data_dir = os.path.dirname(marker)
    paths = [os.path.join(data_dir, n) for n in ("users.json", "devices.json", "sessions.json")]
    for path in paths:
        if os.path.exists(path) and not os.path.exists(path + ".bak"):
            with open(path, "rb") as handle:
                atomic_write(path + ".bak", handle.read())

    if not any(u.get("default") for u in users):
        new = obj._new_default(users, "admin" if home_admin else "viewer")   # one already there keeps its role
        del new["id"], new["profiles"][0]["id"]   # given below, from the kept map on a rerun
        users.append(new)
    kept = _load(marker, {})
    ids, pids = kept.get("users", {}), kept.get("profiles", {})
    ptaken = {p.get("id") for u in users for p in u.get("profiles") or []} | set(pids.values())
    for i, user in enumerate(users):
        key = user["name"].casefold()
        profiles = obj._profiles(user)   # before the defaults below: it takes the old top-level PIN
        had = user.get("id")
        fresh = obj._new_user(users, user["name"], obj._role(user))
        user = users[i] = dict(fresh, **user)
        user["id"] = had or ids.get(key) or fresh["id"]
        for profile in profiles:
            if not profile.get("id"):
                profile["id"] = (profile.get("owner") and pids.get(key)) or obj._new_id("p_", ptaken)
            ptaken.add(profile["id"])
        ids[key], pids[key] = user["id"], obj._find_profile(user, None)["id"]
        if user["default"]:
            default = user["id"]
    owner_profile = {u["id"]: pids[u["name"].casefold()] for u in users}
    own = {u["id"]: {p["id"] for p in u["profiles"]} for u in users}
    roles = {u["id"]: obj._role(u) for u in users}
    # Accounts only: the kept map can name one since removed, and a leftover "default" is not the default user.
    names = {u["name"].casefold(): u["id"] for u in users if not u["default"]}
    # An earlier run's names stay (one may have been renamed since); current names and the default id win.
    mapping = dict(kept.get("reown", {}), **names, **{"": default})
    kept = {"users": ids, "profiles": pids, "reown": mapping}
    _save(marker, kept)

    def user_id(value):   # a name, or the id an earlier, cut-short run already wrote
        value = str(value or "")
        return names.get(value.casefold()) or (value if value in owner_profile else None)

    devices = _load(paths[1], None)
    if isinstance(devices, dict):
        moved = {}
        for token, item in devices.items():
            if not isinstance(item, dict):
                continue
            uid = user_id(item.get("linked_by") or item.get("user"))
            if not uid:
                continue
            on = user_id(item.get("user"))
            if not on:
                continue
            profile = item.get("profile")   # one is stored after an earlier, cut-short run
            if on != uid:   # switched to another account: back to who signed it in, with no more rights than it had
                item.update(cap=lower_role(item.get("cap"), roles[on]), pin=None, top=None)
                profile = None
            if profile is not None and profile not in own[uid]:
                continue   # a profile since deleted: the main one could give it more than it had
            item.update(user=uid, linked_by=uid, profile=profile or owner_profile[uid])
            moved[token] = item
        _save(paths[1], moved)
    sessions = _load(paths[2], None)
    if isinstance(sessions, dict):
        _save(paths[2], {k: dict(v, user=user_id(v.get("user"))) for k, v in sessions.items()
                         if isinstance(v, dict) and user_id(v.get("user"))})
    _save(paths[0], users)
    _save(marker, dict(kept, saved=True))


class Sessions:
    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "sessions.json")
        self.lock = threading.RLock()   # Links.poll holds this across the final check and mint
        self.load()

    def load(self):
        """Read the file (again: a restore's migration writes it). The caller holds the lock, but for __init__."""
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
                try:   # the token is good either way: a full disk must not fail the request
                    self._save()
                except OSError as exc:
                    log.warning("cannot save when a session was last used: %s", type(exc).__name__)
            return item["user"]

    def active_key(self, key, user):
        """Check an originating session without retaining its bearer or extending its life."""
        with self.lock:
            item = self.items.get(key)
            return bool(item and item["user"] == user and not self._expired(item, time.time()))

    def end(self, token):
        with self.lock:
            if token and self._key(token) in self.items:
                self._keep({k: v for k, v in self.items.items() if k != self._key(token)})

    def end_user(self, name, keep=None):
        """keep: the token of the one session that stays."""
        key, kept = str(name or "").casefold(), keep and self._key(keep)
        with self.lock:
            self._keep({k: v for k, v in self.items.items() if k == kept or str(v.get("user", "")).casefold() != key})


class Devices:
    """Bearer tokens, one per device: stored as their SHA-256, ended by a revoke, with the account, or after
    DEVICE_DAYS unused."""

    def __init__(self, data_dir):
        self.path = os.path.join(data_dir, "devices.json")
        self.lock = threading.RLock()   # Links.poll holds this across the final check and mint
        self.load()

    def load(self):
        """As Sessions.load."""
        data, now = _load(self.path, {}), time.time()
        self.items = {k: v for k, v in data.items() if isinstance(v, dict) and v.get("id") and v.get("cap") in ROLES
                      and now - v.get("used", 0) <= DEVICE_DAYS * 86400} if isinstance(data, dict) else {}

    @staticmethod
    def _name(name):
        name = name.strip() if isinstance(name, str) else ""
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

    def create(self, user, name, kind, cap, linked_by=None, pin=None, top=None, profile=None, *, home=False, viewer_only=False):
        """(device id, token). The token is returned this once. linked_by: the account it ends with too, user's own by
        default. profile: the id of the profile open on it. pin: as for set_profile; top: the most it can do while that PIN
        lifts it, None for its account's role."""
        name = self.check(name, kind)
        Users._check_role(cap)
        token, device_id, now = secrets.token_urlsafe(32), secrets.token_hex(8), time.time()
        with self.lock:
            # An app that signs in again instead of keeping its token would otherwise add a device each time.
            own = sorted((k for k, v in self.items.items() if v["user"].casefold() == user.casefold()),
                         key=lambda k: self.items[k]["used"])
            kept = self.items.copy()
            for key in own[:max(0, len(own) - DEVICE_MAX + 1)]:
                del kept[key]
            # linked_by: the account it was signed in with (for a TV linked by a device, that device's). "user" is the
            # profile it is on now.
            kept[Sessions._key(token)] = {"id": device_id, "user": user, "linked_by": linked_by or user, "name": name,
                                                "kind": kind, "cap": cap, "pin": pin, "top": top, "profile": profile,
                                                "created": now, "used": now}
            if home:
                kept[Sessions._key(token)]["home"] = True
            if viewer_only:
                kept[Sessions._key(token)]["viewer_only"] = True
            self._keep(kept)
            if len(own) >= DEVICE_MAX:
                log.info("device limit reached, signed out %d least recently used device(s)", len(own) - DEVICE_MAX + 1)
        return device_id, token

    def lookup(self, token):
        """The token's device ({"id", "user", "name", "kind", "cap", "linked_by", "pin", "top", "profile"}),
        or None. Only remote viewer grants include viewer_only=True."""
        now = time.time()
        with self.lock:
            item = self.items.get(Sessions._key(token))
            if not item or now - item["used"] > DEVICE_DAYS * 86400:
                return None
            if now - item["used"] > TOUCH_EVERY:
                item["used"] = now
                try:   # as in Sessions.user_for
                    _save(self.path, self.items)
                except OSError as exc:
                    log.warning("cannot save when a device was last used: %s", type(exc).__name__)
            device = {k: item[k] for k in ("id", "user", "name", "kind", "cap")}
            device.update(linked_by=item.get("linked_by") or item["user"], pin=item.get("pin"),
                          top=item.get("top"), profile=item.get("profile"))
            if item.get("viewer_only"):
                device["viewer_only"] = True
            return device

    def list(self, user=None):
        """Every device, or one account's. Never a token or its hash."""
        with self.lock:
            return [dict({k: v[k] for k in v if k not in ("linked_by", "pin", "top", "home", "viewer_only")}, profile=v.get("profile"))
                    for v in self.items.values()
                    if user is None or v["user"].casefold() == user.casefold()]

    def _set(self, device_id, **fields):
        """True when there is such a device."""
        with self.lock:
            found = self._find(device_id)
            if found:
                self.items[found].update(fields)
                _save(self.path, self.items)
            return bool(found)

    def set_profile(self, device_id, profile, pin=None):
        """Open another profile of the device's user. pin: Users.pin_mark() of the PIN the profile was opened with: while
        it is the profile's, the cap does not hold."""
        return self._set(device_id, profile=profile, pin=pin, top=None)

    def rename(self, device_id, name):
        return self._set(device_id, name=self._name(name))

    def set_home_role(self, user, role):
        """Only direct home tokens follow an explicit admin edit. A linked TV keeps its chosen ceiling."""
        with self.lock:
            kept = self.items.copy()
            for key, item in self.items.items():
                if item["user"] == user and item.get("home") and item["cap"] != role:
                    kept[key] = dict(item, cap=role)
            if kept != self.items:
                self._keep(kept)

    def _keep(self, kept):
        """Drop every other device: saved first, so one that could not be dropped on disk can be dropped again."""
        _save(self.path, kept)
        self.items = kept

    def active_id(self, device_id, user):
        """Check the originating device's account and lifetime without touching it."""
        with self.lock:
            key = self._find(device_id)
            item = self.items.get(key)
            return bool(item and item["user"] == user and time.time() - item["used"] <= DEVICE_DAYS * 86400)

    def revoke(self, device_id):
        """True when there was such a device."""
        with self.lock:
            found = self._find(device_id)
            if found:
                self._keep({k: v for k, v in self.items.items() if k != found})
            return bool(found)

    def end_user(self, name, keep=None):
        """End the devices on this account, and those signed in with it that are on another profile now. keep: the id
        of the one device that stays."""
        key = str(name or "").casefold()
        with self.lock:
            kept = {k: v for k, v in self.items.items()
                    if v["id"] == keep or key not in (v["user"].casefold(), str(v.get("linked_by") or "").casefold())}
            if len(kept) != len(self.items):
                self._keep(kept)


class Links:
    """A restart drops all waiting TVs. Local links start with the TV's address and displayed code.
    Approval adds the user, cap and linked_by. Remote links already have an approving user, no
    address and code=None. Poll checks their registered URL and waits until they are ready."""

    def __init__(self):
        self.lock = threading.Lock()
        self.items = {}   # Local links by device code, remote links by "remote:" + proof.

    def _live(self):
        now = time.monotonic()
        self.items = {k: v for k, v in self.items.items() if now - v["started"] < LINK_SECONDS and now < v.get("deadline", float("inf"))}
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
            # Six digits belong to Away from home. Local codes always contain a letter.
            while code is None or code in taken or code.isdigit():
                code = "".join(secrets.choice(APP_ALPHABET) for _ in range(LINK_LENGTH))
            device_code = secrets.token_urlsafe(32)
            items[device_code] = {"code": code, "name": name, "kind": kind, "started": now, "polled": None,
                                  "address": address}
        return {"device_code": device_code, "user_code": code, "expires_in": LINK_SECONDS, "interval": LINK_POLL}

    def approve(self, user_code, user, cap, linked_by=None, still=lambda: True, pin=None, top=None,
                profile=None):
        """The device's (name, kind), or None when no waiting link has this code. A code works once. linked_by, pin and
        top and profile: as for Devices.create. still(): whether the approver is still signed in, asked under the lock, so an approval that a
        sign-out overtook links nothing."""
        code = re.sub(r"[\s-]", "", user_code).lower() if isinstance(user_code, str) else ""
        with self.lock:
            link = next((v for v in self._live().values() if v["code"] == code and "user" not in v), None)
            if not link or not still():
                return None
            link.update(user=user, cap=cap, linked_by=linked_by or user, pin=pin, top=top, profile=profile)
            return link["name"], link["kind"]

    def remote(self, proof, url, user, cap, linked_by, still, pin, top, profile, deadline, credential):
        """Keep the owner for end_user, but block redemption until /ready succeeds."""
        with self.lock:
            key = "remote:" + proof
            if key in self._live() or deadline <= time.monotonic() or not still():
                return None
            link = dict(code=None, name="Remote TV " + secrets.token_hex(3), kind="tv", started=time.monotonic(),
                        polled=None, user=user, cap=cap, linked_by=linked_by or user,
                        pin=pin, top=top, profile=profile, url=url, ready=False, deadline=deadline,
                        credential=credential, redeeming=False)
            self.items[key] = link
            return link

    def finish_remote(self, proof, link, still):
        with self.lock:
            if self._live().get("remote:" + proof) is not link or not still():
                return None
            link["ready"] = True
            return link["name"], link["kind"]

    def cancel_remote(self, proof, link):
        with self.lock:
            key = "remote:" + proof
            if self.items.get(key) is link:
                self.items.pop(key, None)

    def cancel_all_remote(self):
        with self.lock:
            self.items = {k: v for k, v in self.items.items() if not k.startswith("remote:")}

    def end_credential(self, credential, revoke):
        """Serialize credential revocation against final device creation."""
        with self.lock:
            result = revoke()
            self.items = {k: v for k, v in self.items.items() if v.get("credential") != credential}
            return result

    def end_profile(self, user, profile, revoke):
        """Serialize profile deletion and its device revocations with remote minting."""
        with self.lock:
            result = revoke()
            self.items = {k: v for k, v in self.items.items()
                          if not (v.get("user") == user and v.get("profile") == profile)}
            return result

    def poll(self, device_code, prepare, registration=lambda: ("", False), none_made=lambda: True,
             credential_alive=lambda credential, user: False, redeem=lambda proof: "expired",
             credential_lock=None):
        """Return pending, slow_down, expired or the result of create().
        Remote account reads and directory redemption run outside the links lock.
        Recheck the exact approval, deadline, registration and authorization before
        creating a device under the lock. Directory cancellation and redemption
        are serialized there, and credential revocation is serialized here."""
        def too_soon(link):
            now = time.monotonic()
            if link["polled"] is not None and now - link["polled"] < LINK_POLL:
                return True
            link["polled"] = now
            return False

        def prepare_device(link):
            return prepare(link["user"], link["name"], link["kind"], link["cap"], link["linked_by"],
                           link["pin"], link["top"], link["profile"])

        if not isinstance(device_code, str):
            return "expired"
        remote = device_code.startswith("remote:")
        if not remote:
            with self.lock:
                link = self._live().get(device_code)
                if not link:
                    return "expired"
                if too_soon(link):
                    return "slow_down"
                if "user" not in link:
                    return "pending"
                create = prepare_device(link)
                made = create() if create else "expired"
                del self.items[device_code]
                return made

        if credential_lock is None or not re.fullmatch("[a-f0-9]{64}", device_code[7:]):
            return "expired"
        proof = hashlib.sha256(device_code[7:].encode()).hexdigest()
        key = "remote:" + proof

        def current(approval):
            return self._live().get(key) is approval

        def authorized(approval):
            return credential_alive(approval["credential"], approval["user"])

        with self.lock:
            approval = self._live().get(key)
            if not approval:
                return "expired"
            url, active = registration()
            if approval["url"] != url or not authorized(approval):
                del self.items[key]
                return "expired"
            if approval["redeeming"] or time.monotonic() < approval.get("retry_at", 0) or too_soon(approval):
                return "slow_down"
            ready = approval["ready"] and active

        missing = none_made()
        create = prepare_device(approval) if ready and not missing else None
        with self.lock:
            if not current(approval):
                return "expired"
            url, active = registration()
            if missing or approval["url"] != url or not authorized(approval):
                del self.items[key]
                return "expired"
            if not active or not ready:
                return "pending"
            if not create:
                del self.items[key]
                return "expired"
            if approval["redeeming"] or time.monotonic() < approval.get("retry_at", 0):
                return "slow_down"
            approval["redeeming"] = True

        # The directory consumes its proof once, outside the lock. If its response
        # is lost, no device is minted; the user starts again with a fresh code.
        try:
            result = redeem(proof)
        except Exception:
            with self.lock:
                if self.items.get(key) is approval:
                    del self.items[key]
            raise
        with self.lock:
            if not current(approval):
                return "expired"
            # Automatic eviction takes only the credential store lock. Hold it
            # through insertion, in the same sessions-before-devices order as restore.
            with credential_lock(approval["credential"]):
                url, active = registration()
                if not current(approval):
                    return "expired"
                if not authorized(approval) or approval["url"] != url:
                    del self.items[key]
                    return "expired"
                if result == "slow_down":
                    approval["redeeming"] = False
                    approval["retry_at"] = time.monotonic() + 60  # Worker Retry-After, never extend deadline
                    return result if active else "pending"
                del self.items[key]
                return create() if active and result == "ready" else "expired"

    def end_user(self, name):
        """Drop what the account approved and no TV has collected yet."""
        key = str(name or "").casefold()
        with self.lock:
            self.items = {k: v for k, v in self.items.items() if "user" not in v or key not in (
                v["user"].casefold(), v["linked_by"].casefold())}


class PairAttempts:
    """Account and source budgets are reserved atomically and refunded by identity, not by recency."""
    def __init__(self):
        self.lock = threading.Lock()
        self.attempts = {}

    def reserve(self, source, user):
        keys = ("source:" + FailLimit.key(source), "account:" + user)
        now = time.monotonic()
        marker = object()
        with self.lock:
            def prune(key):
                kept = {m: t for m, t in self.attempts.get(key, {}).items() if now - t < FAIL_WINDOW}
                if kept:
                    self.attempts[key] = kept
                else:
                    self.attempts.pop(key, None)
                return kept

            if any(len(prune(key)) >= FAIL_LIMIT for key in keys):
                return None
            if len(self.attempts) + len(keys) > 4096:
                for key in list(self.attempts):
                    prune(key)
                if len(self.attempts) + sum(key not in self.attempts for key in keys) > 4096:
                    return None
            for key in keys:
                self.attempts.setdefault(key, {})[marker] = now
            return keys, marker

    def refund(self, reservation):
        keys, marker = reservation
        with self.lock:
            for key in keys:
                attempts = self.attempts.get(key)
                if attempts is not None:
                    attempts.pop(marker, None)
                    if not attempts:
                        self.attempts.pop(key, None)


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
