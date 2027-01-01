"""The client API (/client/v1), against the real HTTP server. tests/fixtures/clientapi holds one recorded answer per
request; the client repos copy them, so a live answer must have exactly their keys."""
import base64
import contextlib
import json
import logging
import os
import re
import shutil
import stat
import tempfile
import time
import types
import unittest
import urllib.parse
from unittest import mock

from app import VERSION
from app import audit
from app import auth
from app import clientapi
from app import feedhealth
from app import main
from app import pvr
from app import server as servermod
from app.providers import net
from tests.test_auth_server import remote
from tests.test_hdhomerun import BRIDGE_URL, BridgeHlsCase
from tests.test_pvr_api import FAIRPLAY, PvrCase, PvrChannelsCase, _channel, _prog
from tests.test_server_api import ApiTestCase

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "fixtures", "clientapi")
OPENAPI = os.path.join(HERE, "..", "docs", "client-api", "openapi.yaml")
PASSWORD = "s3cret-pass"


class IdentityTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = os.path.join(self.dir, "server.json")

    def test_made_once(self):
        made = clientapi.identity(self.dir)
        self.assertRegex(made["id"], r"^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$")
        self.assertEqual(len(base64.b64decode(made["key"])), 32)
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)
        self.assertEqual(clientapi.identity(self.dir), made)

    def test_a_damaged_file_is_made_again(self):
        for text in ("", "{", "[]", '{"id": "x"}', '{"id": "", "key": "eA=="}', '{"id": "x", "key": "eA=="}', '{"id": "x", "key": 5}'):
            with open(self.path, "w") as handle:
                handle.write(text)
            with self.assertLogs("coax.clientapi", "WARNING"):
                made = clientapi.identity(self.dir)
            self.assertEqual(clientapi.identity(self.dir), made, text)

    def test_a_file_it_cannot_read_is_left_alone(self):
        made = clientapi.identity(self.dir)
        with mock.patch("builtins.open", side_effect=PermissionError("no")), self.assertLogs("coax.clientapi", "ERROR"):
            self.assertNotEqual(clientapi.identity(self.dir)["id"], made["id"])   # for this run only
        self.assertEqual(clientapi.identity(self.dir), made)

    def test_a_disk_it_cannot_write_does_not_stop_the_server(self):
        with mock.patch.object(clientapi, "atomic_write", side_effect=OSError("full")), \
                self.assertLogs("coax.clientapi", "ERROR"):
            self.assertTrue(clientapi.identity(self.dir)["id"])


class ClientApiCase(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.app.users.add("Keith", PASSWORD)
        self.app.users.add("Sam", PASSWORD, "viewer")

    def ask(self, method, path, token=None, body=None, **headers):
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        return self.request(method, "/client/v1" + path, body, headers=headers)[:2]

    def login(self, name="Sam", password=PASSWORD, device_name="Sam's phone", kind="app"):
        return self.ask("POST", "/login", body={"name": name, "password": password, "device_name": device_name, "kind": kind})

    def events(self):
        return list(reversed(audit.read(self.store.data_dir)))

    def assertAnswer(self, answer, fixture):
        with open(os.path.join(FIXTURES, fixture + ".json")) as handle:
            want = json.load(handle)

        def shape(value):
            if isinstance(value, list):
                return [shape(v) for v in value[:1]]
            return {k: shape(v) for k, v in value.items()} if isinstance(value, dict) else type(value)
        self.assertEqual(shape(answer), shape(want))


class AccountTests(ClientApiCase):
    NEW = "another-pass"

    def token(self, name="Sam", kind="app"):
        return self.login(name, device_name=kind, kind=kind)[1]["token"]

    def change(self, token, current=PASSWORD, password=NEW):
        return self.ask("PUT", "/me/password", token, {"current": current, "password": password})

    def test_email(self):
        token = self.token()
        self.assertEqual(self.ask("GET", "/me", token)[1]["email"], "")   # an account from before emails
        self.assertEqual(self.ask("PUT", "/me", token, {"email": " sam@example.com "}), (200, {"email": "sam@example.com"}))
        self.assertEqual(self.ask("GET", "/me", token)[1]["email"], "sam@example.com")
        self.assertNotIn("email", json.dumps(self.ask("GET", "/profiles", token)[1]))
        for bad in ("nope", "a @b.com", "a\ud800@b", "a\x00@b", "x@" + "y" * 260, None, 5):
            self.assertEqual(self.ask("PUT", "/me", token, {"email": bad})[0], 400, bad)
        self.assertEqual(self.ask("PUT", "/me", token, {"email": ""}), (200, {"email": ""}))

    def test_password_keeps_only_the_caller_signed_in(self):
        mine, other = self.token(), self.token(kind="tv")
        cookie = self.app.sessions.create(self.app.users.id_of("Sam"))
        self.assertEqual(self.change(mine), (200, {}))
        self.assertEqual([self.ask("GET", "/me", t)[0] for t in (mine, other)], [200, 401])
        self.assertIsNone(self.app.sessions.user_for(cookie))
        self.assertEqual((self.login()[0], self.login(password=self.NEW)[0]), (401, 200))

    def test_password_from_a_browser_keeps_its_session(self):
        cookie, other = self.app.sessions.create(self.app.users.id_of("Sam")), self.app.sessions.create(self.app.users.id_of("Sam"))
        token = self.token()
        with remote():
            status = self.ask("PUT", "/me/password", body={"current": PASSWORD, "password": self.NEW},
                              Cookie="%s=%s" % (auth.COOKIE, cookie))[0]
        self.assertEqual(status, 200)
        self.assertEqual((self.app.sessions.user_for(cookie), self.app.sessions.user_for(other)),
                         (self.app.users.id_of("Sam"), None))
        self.assertEqual(self.ask("GET", "/me", token)[0], 401)

    def test_a_sign_out_that_fails_leaves_the_password_to_try_again(self):
        mine, other = self.token(), self.token(kind="tv")
        with mock.patch.object(self.app.devices, "_keep", side_effect=OSError("full")), self.assertLogs("coax", "ERROR"):
            self.assertEqual(self.change(mine)[0], 500)
        self.assertEqual(self.app.users.check("Sam", PASSWORD), "Sam")
        self.assertEqual(self.change(mine), (200, {}))
        self.assertEqual(self.ask("GET", "/me", other)[0], 401)

    def test_a_sign_in_between_the_sign_outs_does_not_outlast_a_failed_one(self):
        mine, real, late, stored = self.token(), self.app.sessions.end_user, [], []

        def end_user(name, keep=None):   # the first call of each sign-out
            stored.append(self.app.users.check("Sam", self.NEW))
            if late:
                raise OSError("full")
            real(name, keep)

        def drop_links(name):
            late.append(self.token(kind="tv"))   # signs in with the old password before the new one is saved
        with mock.patch.object(self.app.sessions, "end_user", end_user), \
                mock.patch.object(self.app.links, "end_user", drop_links), \
                mock.patch.object(self.app.devices, "end_user"), \
                mock.patch.object(auth, "FAIL_LIMIT", 2), self.assertLogs("coax", "ERROR"):
            self.assertEqual([self.change(mine)[0] for _ in range(3)], [500] * 3)   # no 429: the password was right
        self.assertEqual(stored[:2], [None, "Sam"])       # it failed after the new one was saved
        self.assertEqual(self.app.users.check("Sam", PASSWORD), "Sam")
        self.assertEqual(self.change(mine), (200, {}))
        self.assertEqual(self.ask("GET", "/me", late[0])[0], 401)

    def test_refusals(self):
        token = self.token()
        self.assertEqual(self.change(token, "wrong-pass")[0], 403)   # never 401: the app would drop its token
        self.assertEqual(self.change(token, password="short")[0], 400)
        with mock.patch.object(auth, "FAIL_LIMIT", 2):
            self.assertEqual((self.change(token, "wrong-pass")[0], self.change(token)[0]), (403, 429))
        self.assertEqual(self.app.users.check("Sam", PASSWORD), "Sam")

    def test_without_the_account_nothing_changes(self):
        self.assertEqual(self.change(None)[0], 403)   # at home without a sign-in
        self.assertEqual(self.ask("PUT", "/me", body={"email": "a@b.c"})[0], 403)
        self.assertNotIn("email", self.ask("GET", "/me")[1])
        _, token = self.app.devices.create(self.app.users.id_of("Keith"), "TV", "tv", "viewer")   # an admin's account, linked as a viewer
        self.assertEqual(self.change(token)[0], 403)
        self.assertEqual(self.ask("PUT", "/me", token, {"email": "a@b.c"})[0], 403)
        self.assertNotIn("email", self.ask("GET", "/me", token)[1])
        with remote():
            self.assertEqual(self.change(None)[0], 401)


class ClientApiTests(ClientApiCase):
    def test_server_is_open(self):
        with remote(), mock.patch("socket.gethostname", return_value="living-room"):
            status, answer = self.ask("GET", "/server")
        self.assertEqual(status, 200)
        self.assertAnswer(answer, "server")
        self.assertEqual(answer, {"id": clientapi.identity(self.store.data_dir)["id"], "name": answer["name"], "version": VERSION,
                                  "api": 1, "accounts": True, "signin_at_home": False, "link": True, "remote_url": ""})
        self.assertEqual(answer["name"], "Coax living-room")
        with remote(), mock.patch("socket.gethostname", return_value="a0123456789b"):
            self.assertEqual(self.ask("GET", "/server")[1]["name"], "Coax")

    def test_server_says_what_is_set_up(self):
        self.store.update(lambda cfg: cfg.update(access={"require_signin_at_home": True}))
        self.app.tunnel = types.SimpleNamespace(status=lambda: state)
        self.app.users = auth.Users(tempfile.mkdtemp(dir=self.dir))
        url = "https://coax.example.com"
        for name, want in (("connected", url), ("starting", ""), ("restarting", "")):
            state = {"state": name, "url": url}
            answer = self.ask("GET", "/server")[1]
            self.assertEqual((answer["remote_url"], answer["signin_at_home"], answer["accounts"]), (want, True, False))

    def test_login_makes_a_device(self):
        with remote():
            status, answer = self.login(name="sam", device_name=" Sam's phone ")
            self.assertEqual(status, 200, answer)
            self.assertAnswer(answer, "login")
            self.assertEqual((answer["user"], answer["role"]), ("Sam", "viewer"))
            status, me = self.ask("GET", "/me", answer["token"])
        self.assertAnswer(me, "me")
        self.assertEqual((status, me), (200, {"user": "Sam", "role": "viewer", "home": False, "device": {
            "id": answer["device_id"], "name": "Sam's phone", "kind": "app"}, "email": "",
            "profile_id": self.app.users.profile("Sam", None)["id"], "profile": "Sam", "user_id": self.app.users.id_of("Sam")}))
        self.assertTrue(self.ask("GET", "/me", answer["token"])[1]["home"])
        self.assertEqual([d["cap"] for d in self.app.devices.list()], ["viewer"])   # what its account could grant
        rows = self.events()
        self.assertEqual([(r["event"], r["user"], r["via"]) for r in rows],
                         [("login", "Sam", "remote"), ("device_added", "Sam", "remote")])
        self.assertTrue(rows[0]["via_client"])
        self.assertEqual((rows[1]["name"], rows[1]["kind"]), ("Sam's phone", "app"))
        for secret in (answer["token"], auth.Sessions._key(answer["token"]), PASSWORD):
            self.assertNotIn(secret, json.dumps(rows))

    def test_a_wrong_password(self):
        with remote():
            status, answer = self.login(password="wrong-pass")
            self.assertEqual(status, 401)
            self.assertAnswer(answer, "error")
            self.assertEqual(self.login(name="hunter2-typed-here")[0], 401)
        self.assertEqual([(r["event"], r["name"], r["via_client"]) for r in self.events()],
                         [("login_failed", "Sam", True), ("login_failed", "(unknown)", True)])
        self.assertEqual(self.app.devices.list(), [])

    def test_failed_sign_ins_count_with_the_web_uis(self):
        with remote():
            for i in range(auth.FAIL_LIMIT):
                web = i % 2 and self.request("POST", "/api/auth/login", {"name": "Sam", "password": "wrong-pass"})[0]
                self.assertEqual(web or self.login(password="wrong-pass")[0], 401)
            self.assertEqual(self.login()[0], 429)
            self.assertEqual(self.request("POST", "/api/auth/login", {"name": "Sam", "password": PASSWORD})[0], 429)

    def test_ones_own_sign_in_gives_no_new_tries(self):
        web = lambda: self.request("POST", "/api/auth/login", {"name": "Sam", "password": PASSWORD})[0]   # noqa: E731
        with remote():
            for i in range(auth.FAIL_LIMIT - 1):
                self.assertEqual(self.login("Keith", "guess-%04d" % i)[0], 401)
                self.assertEqual(self.login()[0] if i % 2 else web(), 200)   # and takes none itself
            self.assertEqual(self.login("Keith", "guess-last")[0], 401)
            self.assertEqual((self.login("Keith", "guess-more")[0], web(), self.login()[0]), (429, 429, 429))

    def test_a_device_on_another_profile_ends_with_the_account_that_signed_it_in(self):
        for method, path, body in (("PUT", "/api/users/Pat", {"password": "another-pass"}),
                                   ("PUT", "/api/users/Pat/role", {"role": "viewer"}), ("DELETE", "/api/users/Pat", None)):
            if not self.app.users.find_name("Pat"):
                self.app.users.add("Pat", PASSWORD)
            self.app.users.set_role("Pat", "admin")
            # A stored device that Pat's sign-in had switched to Sam: the migration keeps it.
            token = self.app.devices.create(self.app.users.id_of("Sam"), "Phone", "app", "admin",
                                            linked_by=self.app.users.id_of("Pat"))[1]
            self.assertEqual(self.ask("GET", "/me", token)[1]["user"], "Sam")
            self.assertEqual(self.request(method, path, body)[0], 200)
            self.assertEqual(self.ask("GET", "/me", token)[0], 401, path)

    def test_a_bad_device_is_refused_before_the_password_is_checked(self):
        for args in ({"device_name": ""}, {"device_name": "x" * 65}, {"kind": "fridge"}, {"kind": None}, {"kind": ["app"]}):
            right, wrong = self.login(**args), self.login(password="wrong-pass", **args)
            self.assertEqual(right[0], 400, args)
            self.assertEqual(right, wrong)
        self.assertEqual((self.events(), self.app.devices.list()), ([], []))

    def test_no_accounts(self):
        self.app.users = auth.Users(tempfile.mkdtemp(dir=self.dir))
        self.assertEqual(self.login()[0], 403)

    def test_a_stored_role_coax_does_not_know_gets_no_device(self):
        with mock.patch.object(self.app.users, "role", return_value="owner"):
            self.assertEqual(self.login()[0], 403)
        self.assertEqual(self.app.devices.list(), [])

    def test_logout_ends_this_device_only(self):
        one, two = self.login()[1]["token"], self.login(device_name="Den TV", kind="tv")[1]["token"]
        with remote():
            status, answer = self.ask("POST", "/logout", one, {})
            self.assertEqual(status, 200)
            self.assertAnswer(answer, "logout")
            self.assertEqual(self.ask("GET", "/me", one)[0], 401)
            self.assertEqual(self.ask("GET", "/me", two)[0], 200)
        row = self.events()[-1]
        self.assertEqual((row["event"], row["user"], row["name"], row["via_client"]), ("logout", "Sam", "Sam's phone", True))

    def test_without_a_token(self):
        status, me = self.ask("GET", "/me")   # at home
        self.assertAnswer(me, "me-home")
        self.assertEqual((status, me), (200, {"user": "local", "role": "admin", "device": None, "home": True}))
        self.assertEqual(self.ask("POST", "/logout", body={})[0], 400)
        with remote():
            for method, path in (("GET", "/me"), ("POST", "/logout"), ("GET", "/nope"), ("GET", "/server/x")):
                status, answer = self.ask(method, path)
                self.assertEqual(status, 401, path)
                self.assertAnswer(answer, "error")
        for want, method, path in ((404, "GET", "/nope"), (405, "POST", "/server"), (405, "GET", "/login")):
            status, answer = self.ask(method, path)
            self.assertEqual(status, want, path)
            self.assertAnswer(answer, "error")

    def test_the_openapi_file_has_every_route(self):
        found, path = set(), None
        with open(OPENAPI, encoding="utf-8") as handle:
            for line in handle:
                at = re.match(r"  (/client/v1\S*):$", line)
                path = at.group(1) if at else path
                method = re.match(r"    (get|post|put|delete):$", line)
                if method:
                    found.add((method.group(1).upper(), path))
        # A path parameter is {name} in the file and a group in the route.
        routes = {(m, re.sub(r"\([^)]*\)", "{}", p).replace("\\", "")) for m, p, *_ in servermod.Handler.ROUTES
                  if p.startswith("/client/")}
        self.assertEqual({(m, re.sub(r"\{[^}]*\}", "{}", p)) for m, p in found}, routes)


class BellTests(ClientApiCase):
    """The web bell: each profile reads and dismisses for itself."""
    def setUp(self):
        super().setUp()
        self.app.users.add("Mia", PASSWORD, "manager")
        self.app.health = feedhealth.FeedHealth(self.store, self.store.data_dir)

    def bell(self, name, method="GET", path=""):
        cookie = "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of(name)))
        status, answer = self.request(method, "/api/notifications" + path, {} if method == "POST" else None,
                                      headers={"Cookie": cookie})[:2]
        self.assertEqual(status, 200)
        return answer

    def test_each_browser_has_its_own_count(self):
        first = self.app.health.note("too many", "Sports", "Too many games")
        self.app.health.note("too many", "Sports", "Still too many")
        self.assertEqual(self.bell("Keith", "POST", "/read")["unread"], 0)
        self.assertEqual(self.bell("Mia")["unread"], 2)
        self.assertEqual(len(self.bell("Keith", "POST", "/%s/dismiss" % first)["items"]), 1)
        self.assertEqual(self.bell("Keith", "POST", "/clear")["items"], [])
        self.assertEqual((len(self.bell("Mia")["items"]), self.bell("Mia")["unread"]), (2, 2))

    def test_only_what_changes_it_for_everyone_is_in_the_audit_log(self):
        keith = "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of("Keith")))

        def call(method, path, body=None):
            return self.request(method, "/api/notifications" + path, body, headers={"Cookie": keith})[:2]
        first = self.app.health.note("too many", "Sports", "Too many games")
        for path in ("/read", "/%s/dismiss" % first, "/clear"):
            self.assertEqual(call("POST", path, {})[0], 200, path)
        status, answer = call("POST", "", {"text": "Dinner"})
        sent = answer["items"][0]["id"]
        with mock.patch.object(self.app.health, "undo", return_value={"id": sent}):
            self.assertEqual(call("POST", "/%s/undo" % sent, {})[0], 200)
        self.assertEqual(call("DELETE", "/" + sent)[0], 200)
        # Each handler audits in finally after sending its response. The threads can finish in any order.
        expected = ["/api/notifications", "/api/notifications/%s/undo" % sent, "/api/notifications/" + sent]
        deadline = time.monotonic() + 2
        while True:
            changes = [r["path"] for r in self.events() if r["event"] == "change"]
            if len(changes) >= len(expected) or time.monotonic() >= deadline:
                break
            time.sleep(0.01)
        self.assertCountEqual(changes, expected)

    def test_a_note_for_a_profile_or_for_everyone(self):
        def main_profile(name):
            account = self.app.users.get(name)
            return account["profiles"][0]["id"] or account["id"]
        keith = main_profile("Keith")
        self.app.users.set_profile("Keith", None, cut=["2"])
        for text, to, uid in (("all", "all", None), ("mine", {"profile": keith}, 1), ("cut", {"profile": keith}, 2),
                              ("theirs", {"profile": main_profile("Mia")}, 1), ("odd", "nobody", None)):
            self.app.health.note("message", "Sam", text, to=to, uid=uid)
        # A cut counts for a filtered request only: at home without a sign-in needed the alert is announced.
        self.assertEqual({n["text"] for n in self.bell("Keith")["items"]}, {"all", "mine", "cut"})
        with remote():
            self.assertEqual({n["text"] for n in self.bell("Keith")["items"]}, {"all", "mine"})


class FavoriteTests(ClientApiCase):
    """The stars of a profile, the same on every device that opens it."""
    def setUp(self):
        super().setUp()
        self.store.update(lambda cfg: cfg.update(channels=[
            {"id": 1, "number": "1", "name": "Raccoon Network HD", "streams": []},
            {"id": 2, "number": "2", "name": "Cat Courtroom", "streams": []}]))

    def token(self, name="Sam"):
        return self.login(name)[1]["token"]

    def change(self, token=None, **body):
        return self.ask("POST", "/favorites", token, body)

    def stars(self, token=None, **headers):
        return self.ask("GET", "/favorites", token, **headers)

    def cookie(self, name):
        return "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of(name)))

    def test_a_profile_shares_them_between_its_devices(self):
        phone, tv = self.token(), self.token()
        status, answer = self.change(phone, add=[1, 2])
        self.assertEqual((status, answer), (200, {"favorites": [1, 2]}))
        self.assertAnswer(answer, "favorites")
        self.assertEqual(self.stars(tv), (200, {"favorites": [1, 2]}))
        self.app.users.add_profile("Sam", "Kids")
        self.assertEqual(self.ask("POST", "/profiles/select", tv, {"name": "Kids"})[0], 200)
        self.assertEqual(self.stars(tv), (200, {"favorites": []}))
        self.assertEqual(self.change(phone, remove=[1]), (200, {"favorites": [2]}))

    def test_what_is_added_has_to_be_a_channel(self):
        token = self.token()
        self.assertEqual(self.change(token, add=[1, 999, pvr.GAME_UID_BASE + 6000]), (200, {"favorites": [1]}))
        self.app.users.change_favorites("Sam", None, ["999"], [])   # a channel deleted since
        self.assertEqual(self.change(token, remove=[999]), (200, {"favorites": [1]}))

    def test_a_star_is_no_change_in_the_audit_log(self):
        self.assertEqual(self.change(self.token(), add=[1])[0], 200)
        self.assertEqual([r["path"] for r in self.events() if r["event"] == "change"], [])

    def test_bad_bodies(self):
        token = self.token()
        for body in ([], {"add": "1"}, {"add": [True]}, {"add": ["1"]}, {"remove": [1.0]}):
            self.assertEqual(self.ask("POST", "/favorites", token, body)[0], 400, body)

    def test_a_damaged_list_is_read_for_what_is_good_and_a_change_repairs_it(self):
        token = self.token()
        sam = self.app.users.id_of("Sam")

        def stored():
            with open(self.app.users.path) as handle:
                return next(u for u in json.load(handle) if u.get("id") == sam)

        for damaged, good in ((["abc"], []), ([None], []), (5, []), ("12", []), ({"1": 1}, []),
                              (["2", "²", "-1", 1, "9" * 5000], [2])):
            with open(self.app.users.path) as handle:
                users = json.load(handle)
            next(u for u in users if u.get("id") == sam)["profiles"][0]["favorites"] = damaged
            with open(self.app.users.path, "w") as handle:
                json.dump(users, handle)
            self.assertEqual(self.stars(token), (200, {"favorites": good}), damaged)
            self.assertEqual(self.change(token, add=[1]), (200, {"favorites": [*good, 1]}), damaged)
            self.assertEqual(stored()["profiles"][0]["favorites"], [str(i) for i in [*good, 1]])

    def test_at_home_without_a_token(self):
        self.assertEqual(self.change(add=[1]), (200, {"favorites": [1]}))
        default = self.app.users.default()["id"]
        self.assertEqual(self.app.users.favorites(default, None), ["1"])
        cookie = self.cookie("Keith")   # a browser signed in at home has its own
        self.assertEqual(self.ask("POST", "/favorites", body={"add": [2]}, Cookie=cookie), (200, {"favorites": [2]}))
        self.assertEqual(self.stars(Cookie=cookie), (200, {"favorites": [2]}))
        self.assertEqual(self.app.users.favorites("Keith", None), ["2"])
        self.assertEqual(self.app.users.favorites(default, None), ["1"])

    def test_who_may(self):
        _, tv = self.app.devices.create(self.app.users.id_of("Keith"), "TV", "tv", "viewer")
        with remote():
            self.assertEqual(self.stars()[0], 401)
            self.assertEqual(self.change(add=[1])[0], 401)
            self.assertEqual(self.change(tv, add=[1]), (200, {"favorites": [1]}))


class NotificationTests(ClientApiCase, PvrCase):
    """What an app is told: each profile's own list, and an admin's messages to everyone."""
    def setUp(self):
        super().setUp()
        self.store.update(lambda cfg: cfg.update(
            channels=[{"id": 1, "uuid": "u1", "number": "1", "name": "Raccoon Network HD", "streams": []}],
            lineups=[{"id": "main", "name": "Main", "guide": "per-channel", "channels": [1], "enabled": True}]))
        self.app.health = feedhealth.FeedHealth(self.store, self.store.data_dir)

    def token(self, name="Sam"):
        return self.login(name)[1]["token"]

    def alert(self, order=None, name="Raccoon Network HD"):
        """A managers' note with Undo."""
        return self.app.health._note("blocked", 1, name, ("p1", "1"), "Blocked a stream.",
                                     {"order": order or [], "block": None}, time.time())

    def send(self, body, name="Keith"):
        cookie = "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of(name)))
        return self.request("POST", "/api/notifications", body, headers={"Cookie": cookie})[:2]

    def notes(self, token=None):
        status, answer = self.ask("GET", "/notifications", token)
        self.assertEqual(status, 200, answer)
        return answer

    def kinds(self, token):
        return [n["kind"] for n in self.notes(token)["items"]]

    def actions(self, token, nid):
        return next(n for n in self.notes(token)["items"] if n["id"] == nid)["actions"]

    def test_the_role_of_the_request_decides(self):
        self.alert()
        self.assertEqual(self.send({"text": "Raccoons at 8"})[0], 200)
        _, tv = self.app.devices.create(self.app.users.id_of("Keith"), "TV", "tv", "viewer")
        self.assertEqual(self.kinds(self.token()), ["message"])
        self.assertEqual(self.kinds(self.token("Keith")), ["message", "blocked"])
        self.assertEqual(self.kinds(tv), ["message"])

    def test_a_message(self):
        with remote():   # at home without a sign-in the log would say "local"
            status, answer = self.send({"text": "Raccoons at 8", "channel": 1})
        self.assertEqual((status, [n["text"] for n in answer["items"]]), (200, ["Raccoons at 8"]))
        row = next(r for r in self.events() if r["event"] == "message_sent")
        self.assertEqual((row["user"], row["channel"]), ("Keith", 1))
        self.assertNotIn("text", row)
        token = self.token()
        answer = self.notes(token)
        self.assertAnswer(answer, "notifications")
        item, = answer["items"]
        self.assertEqual(answer["unread"], 1)
        self.assertIs(type(item["t"]), int)
        self.assertEqual({k: item[k] for k in item if k not in ("id", "t")}, {
            "kind": "message", "title": "Message", "text": "Raccoons at 8", "popup": True, "read": False,
            "undone": False, "actions": [{"type": "channel", "label": "Watch Raccoon Network HD", "uid": 1}]})
        self.app.users.set_profile("Sam", None, cut=["1"])
        self.assertEqual(self.actions(token, item["id"]), [])
        self.assertEqual(self.notes(token)["items"][0]["text"], "Raccoons at 8")
        other = self.token("Keith")
        self.assertEqual(len(self.actions(other, item["id"])), 1)
        self.store.update(lambda cfg: cfg.update(channels=[], lineups=[dict(cfg["lineups"][0], channels=[])]))
        self.assertEqual(self.actions(other, item["id"]), [])

    def test_a_login_in_a_channel_name_stays_hidden(self):
        self.store.update(lambda cfg: cfg["channels"][0].update(name="http://tv.example/x?username=sam&password=pw"))
        name = self.store.get()["channels"][0]["name"]
        self.send({"text": "Raccoons at 8", "channel": 1})
        self.alert(name=name)
        _, tv = self.app.devices.create(self.app.users.id_of("Keith"), "TV", "tv", "manager")
        text = json.dumps(self.notes(tv))
        self.assertNotIn("password", text)
        self.assertIn('"Stream blocked: Channel 1"', text)

    def test_a_message_is_shown_as_written(self):
        texts = ["username=sam&password=pw", "Scores at http://tv.example/scores tonight"]   # newest last
        for text in texts:
            self.assertEqual(self.send({"text": text})[0], 200)
        self.app.users.add("Mia", PASSWORD, "manager")
        viewer = self.token()
        cookie = {"Cookie": "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of("Mia")))}
        with remote():   # at home the bell's request would be an admin's
            self.assertEqual([n["text"] for n in self.notes(viewer)["items"]], texts[::-1])
            for method, path in (("GET", ""), ("POST", "/read")):
                answer = self.request(method, "/api/notifications" + path, {} if method == "POST" else None,
                                      headers=cookie)[1]
                self.assertEqual([n["text"] for n in answer["items"]], texts[::-1], path)

    def test_a_providers_login_is_in_no_message(self):
        texts = ["http://tv.example/live/raccoon/trashcan9/1.ts", "The password is trashcan9"]
        self.assertEqual(self.send({"text": texts[0]})[0], 200)   # no login of a provider yet
        self.store.update(lambda cfg: cfg.update(providers=[
            {"id": "p1", "name": "P", "type": "xtream", "server": "http://tv.example",
             "lines": [{"id": "l1", "username": "raccoon", "password": "trashcan9"}]}]))
        for text in texts:
            status, answer = self.send({"text": text})
            self.assertEqual(status, 400, text)
            self.assertIn("login", json.dumps(answer))
        self.assertEqual(self.send({"text": "The raccoon is at http://tv.example/scores"})[0], 200)
        shown = json.dumps(self.notes(self.token()))
        self.assertNotIn("trashcan9", shown)
        self.assertIn("The raccoon is at http://tv.example/scores", shown)

    def test_titles(self):
        for kind, name, title in (("promoted", "Sports", "New main stream: Sports"), ("reordered", "", "Streams reordered"),
                                  ("overflow", "Sports", "Over the game channel limit"), ("message", "", "Message"),
                                  ("recording_stopped", "", "Recording incomplete"),
                                  ("recording_done", "", "Recording finished"), ("desync", "Sports", "Notification")):
            self.assertEqual(clientapi.notification({"id": "1", "t": 1.5, "kind": kind, "channel": name,
                                                     "read": False}, False, None)["title"], title)

    def test_what_is_not_a_message(self):
        for body in ({}, {"text": 5}, {"text": ""}, {"text": "  \n "}, {"text": "r" * 281},
                     {"text": "a\x00"}, {"text": "hi", "channel": 9}, {"text": "hi", "channel": "1"},
                     {"text": "hi", "channel": True}):
            self.assertEqual(self.send(body)[0], 400, body)
        # A game some lineup lists: refused for being a game, not for being unknown.
        with mock.patch.object(pvr, "listed_channel", return_value=({}, "Game")):
            self.assertEqual(self.send({"text": "hi", "channel": pvr.GAME_UID_BASE + 6000})[0], 400)
        self.assertEqual(self.app.health.list(keep=None)["items"], [])
        self.assertEqual(self.send({"text": "r" * 280})[0], 200)
        self.assertEqual(self.send({"text": "two\r\nlines", "channel": None})[1]["items"][0]["text"], "two\nlines")
        self.assertEqual(self.send({"text": "\ta\t\tb\t"})[1]["items"][0]["text"], "a  b")   # pasted text

    def test_a_message_with_nothing_to_see_is_not_one(self):
        for text in ("\u200b", "\ufeff", "\u00ad", "\u200b \n\u00ad\ufeff"):
            self.assertEqual(self.send({"text": text})[0], 400, ascii(text))
        self.assertEqual(self.app.health.list(keep=None)["items"], [])
        for text in ("\U0001F469\u200d\U0001F373", "a\u200bb"):   # beside what can be seen they stay
            self.assertEqual(self.send({"text": text})[1]["items"][0]["text"], text, ascii(text))

    def test_undo(self):
        nid = self.alert()
        stale = self.alert(order=[["p1", "gone"]])
        admin, viewer = self.token("Keith"), self.token()
        self.send({"text": "hi"})
        self.assertEqual(self.actions(admin, nid), [{"type": "undo", "label": "Undo"}])
        message = self.notes(viewer)["items"][0]
        self.assertEqual(message["actions"], [])
        undo = lambda note, token=admin: self.ask("POST", "/notifications/%s/undo" % note, token, {})
        self.assertEqual(undo(nid, viewer)[0], 403)
        self.assertEqual(undo("999")[0], 404)
        self.assertEqual(undo(message["id"])[0], 404)   # nothing to undo
        status, answer = undo(stale)
        self.assertEqual(status, 409)
        self.assertIn("changed since", answer["error"])
        status, answer = undo(nid)
        item = next(n for n in answer["items"] if n["id"] == nid)
        self.assertEqual((status, item["undone"], item["actions"]), (200, True, []))
        self.assertTrue(item["read"])
        self.app.users.add("Mia", PASSWORD, "manager")
        other = next(n for n in self.notes(self.token("Mia"))["items"] if n["id"] == nid)
        self.assertEqual((other["undone"], other["read"]), (True, False))
        gone = self.alert()
        self.ask("POST", "/notifications/%s/dismiss" % gone, admin, {})
        self.assertEqual(undo(gone)[0], 404)   # one this profile no longer sees

    def test_read_dismiss_and_clear_are_the_profiles_own(self):
        self.send({"text": "one"})
        self.send({"text": "two"})
        sam, keith = self.token(), self.token("Keith")
        two, one = [n["id"] for n in self.notes(sam)["items"]]
        self.assertEqual(self.ask("POST", "/notifications/read", sam, {"ids": [one]})[1]["unread"], 1)
        answer = self.ask("POST", "/notifications/%s/dismiss" % two, sam, {})[1]
        self.assertEqual([n["id"] for n in answer["items"]], [one])
        self.assertEqual(self.ask("POST", "/notifications/999/dismiss", sam, {})[0], 404)
        self.assertEqual(self.ask("POST", "/notifications/clear", sam, {}), (200, {"unread": 0, "items": []}))
        self.assertEqual((self.notes(keith)["unread"], len(self.notes(keith)["items"])), (2, 2))
        for body in ({}, {"ids": "x"}, {"ids": [1]}, []):
            self.assertEqual(self.ask("POST", "/notifications/read", keith, body)[0], 400, body)
        self.assertEqual(self.notes(keith)["unread"], 2)

    def test_marking_read_is_no_change_in_the_audit_log(self):
        nid = self.alert()
        token = self.token("Keith")
        for path, body in (("/read", {"ids": [nid]}), ("/%s/undo" % nid, {}), ("/%s/dismiss" % nid, {}), ("/clear", {})):
            self.assertEqual(self.ask("POST", "/notifications" + path, token, body)[0], 200, path)
        self.assertEqual([r["path"] for r in self.events() if r["event"] == "change"],
                         ["/client/v1/notifications/%s/undo" % nid])

    def test_an_admin_deletes_a_message_for_everyone(self):
        alert = self.alert()
        message = self.send({"text": "hi"})[1]["items"][0]["id"]
        self.assertEqual(self.request("DELETE", "/api/notifications/" + alert)[0], 404)
        status, answer = self.request("DELETE", "/api/notifications/" + message)[:2]
        self.assertEqual((status, [n["id"] for n in answer["items"]]), (200, [alert]))
        self.assertEqual(self.notes(self.token())["items"], [])

    def test_without_feed_health(self):
        self.app.health = None
        self.assertEqual(self.ask("GET", "/notifications")[0], 503)
        self.assertEqual(self.send({"text": "hi"})[0], 503)


class ChannelTests(ClientApiCase, PvrChannelsCase):
    """The read routes: app.pvr's answers as an app gets them. More of them: test_pvr_api."""
    def setUp(self):
        super().setUp()
        self.token = self.login()[1]["token"]

    def fixture(self, name):
        with open(os.path.join(FIXTURES, name + ".json")) as handle:
            return json.load(handle)

    def rows(self, lineup="main", **headers):
        status, rows = self.ask("GET", "/lineups/%s/channels" % lineup, self.token, **headers)
        self.assertEqual(status, 200, rows)
        return {row["uid"]: row for row in rows}

    def test_a_viewer_reads_and_nobody_else(self):
        for path in ("/lineups", "/lineups/main/channels", "/lineups/main/epg", "/capabilities"):
            self.assertEqual(self.ask("GET", path)[0], 200)   # at home
            with remote():
                self.assertEqual(self.ask("GET", path)[0], 401)
        for path in ("/lineups/nope/channels", "/lineups/nope/epg"):
            status, answer = self.ask("GET", path, self.token)
            self.assertEqual(status, 404)
            self.assertAnswer(answer, "error")
        self.assertEqual(self.ask("GET", "/lineups/main/epg?start=5&end=4", self.token)[0], 400)

    def test_lineups_and_capabilities(self):
        self.assertAnswer(self.ask("GET", "/lineups", self.token)[1], "lineups")
        self.mutate(lambda cfg: cfg.update(quality={"home": None, "away": {"max_kbps": 4000}}))
        answer = self.ask("GET", "/capabilities", self.token)[1]
        self.assertEqual(answer, self.fixture("capabilities"))

    def test_epg(self):
        self.app._browser = types.SimpleNamespace(
            programmes=lambda *a: {1: [_prog(1_700_000_000, 1_700_003_600, "News", "Morning", "The news", "1.4", "News\nTalk")]})
        path = "/lineups/main/epg?start=1700000000&end=1700086400&channel=1"
        answer = self.ask("GET", path, self.token)[1]
        self.assertEqual(answer, self.fixture("epg"))

    def test_channels(self):
        hls = _channel(4, "Cat Courtroom", number="4", group="News", streams=[
            {"provider": "p1", "stream_id": "4", "format": "hls", "url": "https://bridge.example/hls.m3u8"}])
        self.mutate(lambda cfg: (cfg["channels"].append(hls), cfg["channels"][0].update(name="Raccoon Network HD"), cfg["lineups"].append({
            "id": "hls", "name": "HLS", "guide": "per-channel", "channels": [4], "enabled": True, "direct_hls": True})))
        self.assertEqual(self.rows()[1], self.fixture("channel-ts"))
        self.assertEqual(self.rows("hls")[4], self.fixture("channel-hls"))
        self.resolve_fc(license_type="fairplay", **FAIRPLAY)
        self.add_fc_channel_ref()
        self.assertEqual(self.rows()[3], self.fixture("channel-fairplay"))
        self.resolve_fc()
        self.assertEqual(self.rows()[3], self.fixture("channel-widevine"))
        self.resolve_fc(license_type="playready")
        self.assertEqual(self.rows()[3], self.fixture("channel-unplayable"))

    def test_no_address_or_header_of_the_source(self):
        self.resolve_fc(license_type="fairplay", **FAIRPLAY)
        self.add_fc_channel_ref()
        self.assertTrue(self.rows()[3]["playable"])
        text = json.dumps(self.rows()[3])
        for part in ("prov.example", "lic.example", "fc.example", "X-Key"):
            self.assertNotIn(part, text)

    def test_addresses_are_where_the_app_reached_coax(self):
        self.resolve_fc()
        self.add_fc_channel_ref()
        port, state = self.start_tunnel(), {"state": "connected", "url": "https://coax.example.com"}
        self.app.tunnel = types.SimpleNamespace(status=lambda: state)

        def through_the_tunnel():
            return self.raw("GET", "/client/v1/lineups/main/channels", port=port,
                            headers={"Authorization": "Bearer " + self.token})[:2]
        status, rows = through_the_tunnel()
        self.assertEqual(status, 200)
        self.assertEqual(rows[0]["streams"][0]["url"], "https://coax.example.com/stream/u1.ts")
        self.assertTrue(rows[2]["streams"][0]["drm"]["license_url"].startswith("https://coax.example.com/client/v1/drm/3/"))
        self.assertEqual(self.rows()[1]["streams"][0]["url"], "http://coax:7780/stream/u1.ts")
        state["url"] = ""
        self.assertEqual(through_the_tunnel()[0], 503)
        self.mutate(lambda cfg: cfg["server"].update(base_url=""))
        self.assertEqual(self.ask("GET", "/lineups/main/channels", self.token)[0], 409)


class HomeWithoutAccountTests(PvrChannelsCase):
    """Kodi at home: no account, no token, *Require sign-in at home* off."""
    def test_it_reads_and_plays(self):
        status, answer = self.request("GET", "/client/v1/server")[:2]
        self.assertEqual((status, answer["accounts"], answer["signin_at_home"]), (200, False, False))
        for path in ("/lineups", "/lineups/main/channels", "/lineups/main/epg", "/capabilities"):
            self.assertEqual(self.request("GET", "/client/v1" + path)[0], 200, path)
        self.hub.tune = lambda *a: (None, False)
        self.assertEqual(self.request("GET", "/stream/u1.ts")[0], 503)   # let in, and the stub has no line


class ProfileTests(ClientApiCase):
    """Who's watching: the profiles, their PINs and what a switch may do."""
    def setUp(self):
        super().setUp()
        self.app.users.add("Mia", PASSWORD, "manager")

    def pick(self, token=None, name="default", **more):
        return self.ask("POST", "/profiles/select", token, dict(more, name=name))

    def role_of(self, token):
        return self.ask("GET", "/me", token)[1]["role"]

    def default(self):
        return self.app.users.default()["id"]

    def profile_of(self, user, name, role=None):
        pid = self.app.users.add_profile(user, name)
        self.app.users.set_profile(user, pid, role=role)
        return pid

    def device(self, user, cap, linked_by=None):
        uid = self.app.users.id_of(user)
        return self.app.devices.create(uid, "Old TV", "tv", cap, linked_by and self.app.users.id_of(linked_by))[1]

    def test_the_list(self):
        self.app.users.set_pin("Sam", "1111")
        want = [{"id": self.app.users.profile("Sam", None)["id"], "name": "Sam", "role": "viewer", "pin": True,
                 "owner": True}]
        status, answer = self.ask("GET", "/profiles")   # at home, nobody signed in
        self.assertEqual((status, [(p["name"], p["role"], p["owner"]) for p in answer]), (200, [("default", "admin", True)]))
        self.assertAnswer(answer, "profiles")
        token = self.login()[1]["token"]
        cookie = "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of("Keith")))
        with remote():
            self.assertEqual(self.ask("GET", "/profiles", token), (200, want))
            for headers in ({}, {"Cookie": cookie}):   # a browser's session is not a device
                self.assertEqual(self.ask("GET", "/profiles", **headers)[0], 401)
                self.assertEqual(self.ask("POST", "/profiles/select", body={"name": "Sam"}, **headers)[0], 401)

    def test_a_pick_at_home_makes_a_home_device(self):
        status, answer = self.pick(name="Default", device_name="Den TV")
        self.assertEqual(status, 200, answer)
        self.assertAnswer(answer, "profiles-select-home")
        self.assertEqual((answer["user"], answer["role"]), ("default", "admin"))
        device, = self.app.devices.list()
        self.assertEqual((device["id"], device["user"], device["name"], device["kind"], device["cap"]),
                         (answer["device_id"], self.default(), "Den TV", "home", "admin"))
        self.assertEqual(self.role_of(answer["token"]), "admin")
        row = next(r for r in self.events() if r["event"] == "device_added")
        self.assertEqual((row["user"], row["name"], row["kind"], row["profile"]), ("local", "Den TV", "home", "default"))
        self.assertNotIn(answer["token"], json.dumps(self.events()))
        self.assertEqual(self.pick(kind="tv")[0], 200)   # no name: a made-up one
        self.assertEqual(sorted(d["kind"] for d in self.app.devices.list(self.default())), ["home", "tv"])

    def test_a_pick_that_is_refused_makes_no_device(self):
        self.app.users.set_pin(self.default(), "246824")
        for want, args in ((404, {"name": "nobody"}), (404, {"name": None}), (404, {"name": "Keith"}),
                           (400, {"kind": "fridge"}), (400, {"device_name": "x" * 65}), (403, {}), (403, {"pin": "1111"}),
                           (403, {"pin": 2468})):
            status, answer = self.pick(**args)
            self.assertEqual(status, want, args)
            self.assertAnswer(answer, "error")
        unknown = dict(self.app.users.default(), role="owner")   # a stored role coax does not know
        with mock.patch.object(self.app.users, "default", return_value=unknown):
            self.assertEqual(self.pick(pin="246824")[0], 403)
        self.assertEqual(self.app.devices.list(), [])
        self.assertEqual(self.pick(pin="246824")[0], 200)

    def test_a_home_device_as_a_viewer(self):
        """A device made at home without a sign-in is capped at the default user's role, unless a PIN says otherwise."""
        before = self.pick()[1]["token"]
        self.store.update(lambda cfg: cfg["access"].pop("home_device_admin"))   # a config from before the switch
        self.assertEqual(self.role_of(self.pick()[1]["token"]), "admin")
        cookie = {name: "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of(name))) for name in ("Keith", "Mia")}
        off = {"access": {"home_device_admin": False}}
        with remote():
            self.assertEqual(self.request("PUT", "/api/config", off, headers={"Cookie": cookie["Mia"]})[0], 200)
            self.assertIsNot(self.store.get()["access"].get("home_device_admin"), False)   # a manager changes nothing here
            self.assertEqual(self.request("PUT", "/api/config", {"access": {"home_device_admin": "no"}},
                                          headers={"Cookie": cookie["Keith"]})[0], 400)
            self.assertEqual(self.request("PUT", "/api/config", off, headers={"Cookie": cookie["Keith"]})[0], 200)
        self.assertEqual(self.store.get()["access"], {"require_signin_at_home": False, "home_device_admin": False, "collect_captions": False, "remote_discovery": False, "remote_url": ""})
        self.app.users.set_role(self.default(), "viewer")
        status, answer = self.pick()
        token = answer["token"]
        self.assertEqual((status, answer["role"], self.role_of(token)), (200, "viewer", "viewer"))
        self.assertEqual(self.role_of(before), "viewer")   # its user is a viewer now, whatever its cap
        self.app.users.set_role(self.default(), "admin")
        self.assertEqual((self.role_of(before), self.role_of(token)), ("admin", "viewer"))   # it keeps what it was made with
        self.app.users.set_pin(self.default(), "246824")
        self.assertEqual(self.pick(token, pin="246824")[1]["role"], "admin")
        self.profile_of(self.default(), "Kids")
        self.assertEqual(self.pick(token, "Kids")[1]["role"], "viewer")   # and the cap is there after it

    def test_a_capped_home_device_goes_back_to_its_own_profile(self):
        self.app.users.set_role(self.default(), "viewer")
        token = self.pick()[1]["token"]
        self.app.users.set_role(self.default(), "admin")
        self.profile_of(self.default(), "Kids")
        self.assertEqual(self.pick(token, "Kids")[0], 200)
        self.assertEqual(self.pick(token, "Keith")[0], 404)   # another account
        self.assertEqual(self.ask("GET", "/me", token)[1]["profile"], "Kids")
        status, answer = self.pick(token, "DEFAULT")
        self.assertEqual((status, answer.get("profile"), answer.get("role")), (200, "default", "viewer"))
        self.assertEqual(self.role_of(token), "viewer")

    def test_a_device_switches_profile(self):
        self.profile_of("Keith", "Kids", "viewer")
        token = self.login("Keith")[1]["token"]
        with remote():
            status, answer = self.pick(token, "kids", device_name="ignored")
            self.assertEqual(status, 200, answer)
            self.assertAnswer(answer, "profiles-select-device")
            self.assertEqual((answer["user"], answer["profile"], answer["role"]), ("Keith", "Kids", "viewer"))
            self.assertEqual(self.role_of(token), "viewer")
            self.assertEqual(self.pick(token, "Keith")[0], 200)   # its cap is still admin
            self.assertEqual(self.role_of(token), "admin")
        self.assertEqual(len(self.app.devices.list()), 1)

    def test_only_a_pin_takes_a_device_above_its_cap(self):
        self.profile_of("Keith", "Pat", "recorder")
        token = self.device("Keith", "manager")
        with remote():
            self.assertEqual(self.pick(token, "Keith")[1]["role"], "manager")
            self.app.users.set_pin("Keith", "246824")
            self.assertEqual(self.pick(token, "Keith")[0], 403)
            self.assertEqual(self.pick(token, "Keith", pin="135713")[0], 403)
            self.assertEqual(self.role_of(token), "manager")
            status, answer = self.pick(token, "Keith", pin="246824")
            self.assertEqual((status, answer["user"], answer["role"]), (200, "Keith", "admin"))
            self.assertEqual(self.role_of(token), "admin")
            self.assertEqual(auth.Devices(self.dir).lookup(token), self.app.devices.lookup(token))   # over a restart too
            self.assertNotIn("pin", json.dumps(self.app.devices.list()))
            self.app.users.set_pin("Keith", "999999")   # a new PIN has to be typed again
            self.assertEqual(self.role_of(token), "manager")
            self.assertEqual(self.pick(token, "Keith", pin="999999")[1]["role"], "admin")
            self.app.users.clear_pin("Keith")   # a profile without a PIN never takes a device above its cap
            self.assertEqual(self.role_of(token), "manager")
            self.assertEqual(self.pick(token, "Pat")[1]["role"], "recorder")   # nor does the last PIN on the next profile
            self.app.users.add("Ann", PASSWORD)
            self.assertEqual(self.pick(token, "Ann")[0], 404)
            self.app.users.clear_pin("Keith")
            switched = self.device("Keith", "manager", linked_by="Mia")   # stored: another's sign-in switched it here
            self.assertEqual(self.pick(switched, "Keith"), (403, {"error": "This device cannot switch to that profile."}))
            self.assertEqual(self.pick(switched, "Pat")[0], 200)

    def test_a_switch_without_a_pin_does_not_own_the_account(self):
        other = self.login(device_name="Sam's tablet")[1]
        sam = self.device("Sam", "viewer", linked_by="Mia")   # stored from when Mia's sign-in switched it to Sam
        self.profile_of("Sam", "Kid")
        ask = lambda method, path, body=None: self.request(   # noqa: E731
            method, path, body, headers={"Authorization": "Bearer " + sam})[0]
        changes = (("PUT", "/api/users/Sam/pin", {"pin": "1111"}), ("DELETE", "/api/users/Sam/pin", None),
                   ("PUT", "/api/devices/" + other["device_id"], {"name": "x"}),
                   ("DELETE", "/api/devices/" + other["device_id"], None))
        with remote():
            for method, path, body in changes:
                self.assertEqual(ask(method, path, body), 403, path)
            self.assertEqual(self.ask("GET", "/me", other["token"])[0], 200)
            self.app.users.set_pin("Sam", "246824")
            self.assertEqual(self.pick(sam, "Sam", pin="246824")[0], 200)
            self.assertEqual(ask("PUT", "/api/users/Sam/pin", {"pin": "135713"}), 200)   # it typed the PIN
            self.assertEqual(ask("PUT", "/api/users/Sam/pin", {"pin": "246824"}), 403)   # that PIN is gone
            self.assertEqual(self.pick(sam, "Kid")[0], 200)
            for method, path, body in changes:
                self.assertEqual(ask(method, path, body), 403, path)

    def test_a_tv_linked_by_a_device_a_pin_lifted_ends_as_that_device_does(self):
        self.app.users.add("Pat", PASSWORD)
        self.app.users.set_pin("Pat", "246824")
        self.profile_of("Pat", "Kids")
        token = self.device("Pat", "viewer")
        self.assertEqual(self.pick(token, "Pat", pin="246824")[1]["role"], "admin")

        def tv(token, **body):
            link = self.ask("POST", "/link/start", body={"device_name": "Den TV", "kind": "tv"})[1]
            role = self.ask("POST", "/link/approve", token, dict(body, user_code=link["user_code"]))[1]["role"]
            got = self.ask("POST", "/link/poll", body={"device_code": link["device_code"]})[1]
            self.assertEqual((got["role"], self.role_of(got["token"])), (role, role))
            return got["token"]
        tvs = [tv(token)]
        tvs += [tv(tvs[0]), tv(token, role="recorder"), tv(token, role="viewer")]
        self.assertEqual([self.role_of(t) for t in tvs], ["admin", "admin", "recorder", "viewer"])   # what was picked
        self.assertNotIn('"top"', json.dumps(self.app.devices.list()))
        self.assertEqual(self.pick(tvs[1], "Kids")[1]["role"], "viewer")   # its own cap is the phone's
        self.app.users.set_pin("Pat", "999999")
        self.assertEqual([self.role_of(t) for t in tvs + [token]], ["viewer"] * 5)
        self.assertEqual(self.pick(tvs[2], "Pat", pin="999999")[1]["role"], "admin")   # typed on the TV itself
        self.assertEqual(self.request("DELETE", "/api/users/Pat")[0], 200)
        self.assertEqual([self.ask("GET", "/me", t)[0] for t in tvs + [token]], [401] * 5)

    def test_an_account_changed_during_the_pick_gets_no_device(self):
        create = self.app.devices.create

        def slow(*args, **kwargs):
            made = create(*args, **kwargs)
            self.app.users.set_role(self.default(), "viewer")
            return made
        with mock.patch.object(self.app.devices, "create", slow):
            self.assertEqual(self.pick()[0], 403)
        self.assertEqual(self.app.devices.list(), [])

    def test_wrong_pins_are_limited(self):
        self.app.users.set_pin(self.default(), "246824")
        sam = self.profile_of(self.default(), "Sam", "viewer")   # so a short PIN will do
        self.app.users.set_pin(self.default(), "1111", sam)
        self.profile_of(self.default(), "Mia")
        for i in range(auth.FAIL_LIMIT):   # no reset by a right PIN, a sign-in, a new device or a pick without one
            token = self.pick(name="Mia")[1]["token"]
            self.assertEqual(self.pick(name="Sam", pin="1111")[0], 200)
            self.assertEqual(self.login("Keith")[0], 200)
            self.assertEqual(self.pick(i % 2 and token or None, pin="%04d" % i)[0], 403)
            self.assertEqual(self.pick(token)[0], 403)   # asking without a PIN is no guess
        self.assertEqual(self.pick(pin="246824")[0], 429)
        self.assertEqual(self.pick(token, pin="246824")[0], 429)
        self.assertEqual(self.pick(name="Mia")[0], 200)
        self.assertEqual(self.login("Keith")[0], 200)   # the password sign-in has its own limit
        failed = [r for r in self.events() if r["event"] == "login_failed"]
        self.assertEqual({(r["name"], r["pin"]) for r in failed}, {("default", True)})
        self.assertEqual(len(failed), auth.FAIL_LIMIT)
        self.assertNotIn("246824", json.dumps(self.events()))

    def test_wrong_pins_follow_the_device_to_another_address(self):
        self.app.users.set_pin(self.default(), "246824")
        self.profile_of(self.default(), "Mia")
        token = self.pick(name="Mia")[1]["token"]
        for _ in range(auth.FAIL_LIMIT):
            self.assertEqual(self.pick(token, pin="135713")[0], 403)
        self.app.pin_fails.clear("127.0.0.1")
        for _ in range(auth.FAIL_LIMIT + 1):
            self.assertEqual(self.pick(token, pin="246824")[0], 429)
        self.assertEqual(self.pick(pin="246824")[0], 200)   # what it was refused never locks its address

    def test_wrong_pins_follow_the_account_and_the_profile(self):
        """From new devices signed in by one account, then by another: stored ones, as only those cross accounts."""
        self.app.users.set_pin(self.default(), "246824")
        kid = self.profile_of(self.default(), "Kid", "viewer")
        self.app.users.set_pin(self.default(), "1111", kid)

        def guess(by, pin, name="default"):
            self.app.pin_fails.clear("127.0.0.1")
            token = self.app.devices.create(self.default(), "TV", "tv", "admin", self.app.users.id_of(by))[1]
            return self.pick(token, name, pin=pin)[0]
        self.assertEqual([guess("Sam", "135713") for _ in range(auth.FAIL_LIMIT)], [403] * auth.FAIL_LIMIT)
        self.assertEqual(guess("Sam", "246824"), 429)
        self.assertEqual(guess("Sam", "1111", "Kid"), 429)    # the account
        self.assertEqual(guess("Mia", "246824"), 429)           # the profile
        self.assertEqual(guess("Mia", "1111", "Kid"), 200)
        self.assertEqual(self.pick(pin="246824")[0], 200)   # at home without a sign-in only the address counts

    def test_pins(self):
        users = self.app.users
        for pin in ("123", "123456789", "12a4", "", None, 1234, "\u0661\u0662\u0663\u0664", "1234\n"):
            with self.assertRaises(ValueError):
                users.set_pin("Sam", pin)
        self.assertFalse(users.check_pin("Sam", ""))   # no PIN is not an empty PIN
        self.assertEqual(users.set_pin("sam", "0123"), "Sam")
        self.assertEqual([users.check_pin(n, p) for n, p in (("SAM", "0123"), ("Sam", "123"), ("Sam", 123), ("nobody", "0123"))],
                         [True, False, False, False])
        with open(users.path) as handle:
            stored = next(u for u in json.load(handle) if u["name"] == "Sam")["profiles"][0]["pin"]
        self.assertTrue(stored.startswith("scrypt$"))
        users.clear_pin("Sam")
        self.assertFalse(users.check_pin("Sam", "0123"))

    def test_a_manager_and_an_admin_need_a_longer_pin(self):
        def put(path, body):
            return self.request("PUT", "/api/users/" + path, body)[:2]
        self.app.users.add("Rae", PASSWORD, "recorder")
        for name, short in (("Keith", 400), ("Mia", 400), ("Sam", 200), ("Rae", 200)):
            for pin, want in (("12345", short), ("1234", short), ("123456", 200), ("1234", short)):
                self.assertEqual(put(name + "/pin", {"pin": pin})[0], want, (name, pin))
            self.assertTrue(self.app.users.check_pin(name, "123456" if short == 400 else "1234"))   # a refused one changes nothing
        token = self.login()[1]["token"]
        for role in ("manager", "admin"):
            status, answer = put("Sam/role", {"role": role})
            self.assertEqual((status, "PIN is too short" in answer["error"]), (400, True))
        self.assertEqual(self.role_of(token), "viewer")   # refused: still signed in
        self.assertEqual(put("Sam/role", {"role": "recorder"})[0], 200)
        with open(self.app.users.path) as handle:
            users = json.load(handle)
        next(u for u in users if u["name"] == "Rae")["profiles"][0].pop("pin_digits")   # a length coax does not know
        with open(self.app.users.path, "w") as handle:
            json.dump(users, handle)
        self.assertEqual(put("Rae/role", {"role": "admin"})[0], 400)
        self.app.users.clear_pin("Rae")
        self.assertEqual(put("Rae/role", {"role": "admin"})[0], 200)
        self.app.users.set_pin("Sam", "123456")
        self.assertEqual(put("Sam/role", {"role": "manager"})[0], 200)
        self.assertNotIn("digits", json.dumps(self.request("GET", "/api/users")[1]))

    def test_an_account_sets_its_own_pin_and_an_admin_any(self):
        def ask(method, name, user, body=None):
            cookie = "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of(user)))
            with remote():
                return self.request(method, "/api/users/%s/pin" % name, body, headers={"Cookie": cookie})[:2]
        self.assertEqual(ask("PUT", "sam", "Sam", {"pin": "1234"}), (200, {"pin": True}))
        for method in ("PUT", "DELETE"):
            for name in ("Sam", "Keith", "nobody"):
                self.assertEqual(ask(method, name, "Mia", {"pin": "999999"})[0], 403)
        self.assertTrue(self.app.users.check_pin("Sam", "1234"))
        self.assertEqual(ask("DELETE", "Sam", "Sam"), (200, {"pin": False}))
        self.assertEqual(ask("PUT", "Sam", "Keith", {"pin": "4321"})[0], 200)
        self.assertEqual(ask("PUT", "Sam", "Keith", {"pin": "43"})[0], 400)
        self.assertEqual(ask("PUT", "nobody", "Keith", {"pin": "4321"})[0], 404)
        self.assertTrue(self.app.users.check_pin("Sam", "4321"))


class HomeSignInTests(ClientApiCase):
    """access.require_signin_at_home."""
    MACHINE = ("/stream/nope.ts", "/output/m3u/main.m3u", "/output/m3u/nope.m3u", "/output/xmltv/main.xml", "/livetv/main.m3u",
               "/livetv/nope.xml", "/hdhr/main/discover.json", "/discover.json", "/player_api.php?username=x&password=y", "/get.php?username=x&password=y",
               "/live/x/y/999.ts", "/internal/channels/999", "/healthz")

    def switch(self, on=True):
        self.store.update(lambda cfg: cfg["access"].update(require_signin_at_home=on))

    def test_off_nothing_changes(self):
        self.assertIs(self.store.get()["access"]["require_signin_at_home"], False)
        self.assertEqual(self.request("GET", "/api/config")[0], 200)
        self.assertEqual(self.request("GET", "/")[0], 200)
        self.assertEqual(self.ask("GET", "/me")[1]["user"], "local")

    def test_on_home_signs_in(self):
        self.switch()
        for path in ("/api/config", "/api/users", "/client/v1/me", "/client/v1/profiles", "/client/v1/nope"):
            self.assertEqual(self.request("GET", path)[0], 401, path)
        self.assertEqual(self.ask("POST", "/profiles/select", body={"name": "Keith"})[0], 401)
        self.assertEqual(self.request("PUT", "/api/config", {"access": {"require_signin_at_home": False}})[0], 401)
        for path in ("/", "/app.js", "/stream/../index.html", "/stream/%2e%2e/index.html"):
            self.assertIn(self.request("GET", path)[0], (302, 401), path)
        self.assertEqual(self.request("GET", "/login.html")[0], 200)
        self.assertEqual(self.app.devices.list(), [])
        self.assertEqual(self.request("GET", "/api/auth/me")[1], {"user": None, "role": None, "local": False, "accounts": True})
        self.assertEqual(self.ask("GET", "/server")[1]["signin_at_home"], True)

    def test_on_an_account_works_at_home(self):
        self.switch()
        status, answer = self.login()   # a device
        self.assertEqual(status, 200)
        self.assertEqual(self.ask("GET", "/me", answer["token"])[1]["home"], True)
        self.assertEqual(self.ask("GET", "/profiles", answer["token"])[0], 200)
        res = self.request("POST", "/api/auth/login", {"name": "Keith", "password": PASSWORD})
        cookie = {"Cookie": res[2].getheader("Set-Cookie").split(";")[0]}   # a browser
        status, me, headers = self.request("GET", "/api/auth/me", headers=cookie)[:3]
        self.assertEqual(me, {"user": "Keith", "role": "admin", "local": False, "accounts": True})
        self.assertIn("Max-Age", headers.getheader("Set-Cookie"))   # kept 30 days from the last visit, as away from home
        self.assertEqual(self.request("GET", "/api/config", headers=cookie)[0], 200)
        sam = {"Cookie": "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of("Sam")))}
        self.assertEqual(self.request("GET", "/api/config", headers=sam)[0], 403)
        self.assertEqual(self.request("PUT", "/api/config", {"access": {"require_signin_at_home": False}}, headers=cookie)[0], 200)
        self.assertEqual(self.request("GET", "/api/config")[0], 200)

    def test_on_channels_dvr_and_the_other_machines_need_no_account(self):
        off = [self.request("GET", path)[:2] for path in self.MACHINE]
        self.assertIn(200, [status for status, _ in off])
        self.switch()
        for path, want in zip(self.MACHINE, off):
            self.assertEqual(self.request("GET", path)[:2], want, path)
            self.assertNotIn(want[0], (302, 401), path)

    def test_no_accounts_no_sign_in(self):
        self.switch()
        self.app.users = auth.Users(tempfile.mkdtemp(dir=self.dir))   # users.json gone: nobody could get in
        self.assertEqual(self.request("GET", "/api/config")[0], 200)
        self.assertEqual(self.ask("GET", "/me")[1]["user"], "local")

    def test_an_accounts_file_it_cannot_read_opens_nothing(self):
        self.switch()
        path = self.app.users.path
        for text in ("", "{", "{}", "null", '[{"name": "Keith"}]', "\udcff"):
            with open(path, "w", errors="surrogateescape") as handle:
                handle.write(text)
            self.assertEqual(self.request("GET", "/api/users")[0], 401, text)
            status, answer = self.request("POST", "/api/auth/login", {"name": "Keith", "password": PASSWORD})[:2]
            self.assertEqual(status, 503, text)
            self.assertIn("users.json", answer["error"])
        os.remove(path)
        os.mkdir(path)   # there, and not readable, whoever runs the test
        self.assertEqual(self.request("GET", "/api/users")[0], 401)
        os.rmdir(path)
        self.assertEqual(self.request("GET", "/api/users")[0], 200)
        with open(path, "w") as handle:
            handle.write("[]")
        self.assertEqual(self.request("GET", "/api/users")[0], 200)

    def test_turning_it_on_needs_an_account(self):
        on = {"access": {"require_signin_at_home": True}}
        users, self.app.users = self.app.users, auth.Users(tempfile.mkdtemp(dir=self.dir))
        status, answer = self.request("PUT", "/api/config", on)[:2]
        self.assertEqual(status, 400)
        self.assertIn("account", answer["error"])
        self.assertIs(self.store.get()["access"]["require_signin_at_home"], False)
        self.app.users = users
        self.assertEqual(self.request("PUT", "/api/config", {"access": {"require_signin_at_home": "yes"}})[0], 400)
        self.assertEqual(self.request("PUT", "/api/config", on)[0], 200)
        self.assertIs(self.store.get()["access"]["require_signin_at_home"], True)

    def test_a_restore_leaves_it_alone(self):
        old = self.store.snapshot()
        del old["access"]   # a backup from before the switch
        self.switch()
        self.store.replace(old)
        self.assertIs(self.store.get()["access"]["require_signin_at_home"], True)
        self.switch(False)
        self.store.replace(dict(old, access={"require_signin_at_home": True}))
        self.assertIs(self.store.get()["access"]["require_signin_at_home"], False)


class MediaTokenTests(ClientApiCase, BridgeHlsCase, PvrCase):
    """The t= of playlist and segment addresses, for players that cannot send the device's token."""
    def setUp(self):
        super().setUp()
        with open(os.path.join(self.store_dir, "init.mp4"), "wb") as f:
            f.write(b"INIT")
        self.state["init"] = True
        text = ('#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aac",NAME="English",URI="a0.m3u8"\n'
                '#EXT-X-STREAM-INF:BANDWIDTH=1\nv.m3u8\n')
        upstream = mock.Mock(spec=["iter_content", "close"])
        upstream.iter_content.side_effect = lambda *a, **k: iter([text.encode()])
        patch = mock.patch.object(net, "get", return_value=upstream)
        patch.start()
        self.addCleanup(patch.stop)
        login = self.login()[1]
        self.token, self.device_id = login["token"], login["device_id"]

    def get(self, path, token=None):
        status, body = self.request("GET", path, headers={"Authorization": "Bearer " + token} if token else None)[:2]
        return status, body.decode() if isinstance(body, bytes) else body

    def follow(self, path, token=None):
        """(master, variant, [every address in them]) from the playlists' own addresses, token on the master only."""
        status, master = self.get(path, token)
        self.assertEqual(status, 200, master)
        at = urllib.parse.urljoin(path, master.splitlines()[-1])
        status, variant = self.get(at)
        self.assertEqual(status, 200, variant)
        files = re.findall(r'^seg/.*|(?<=URI=")[^"]*', variant, re.M)
        self.assertEqual(len(files), 3)
        return master, variant, [at] + [urllib.parse.urljoin(at, f) for f in files]

    def mint(self):
        return clientapi.mint(self.app.identity["key"], self.device_id, "u1")

    def test_repeat_segment_reuses_only_the_same_engine_snapshot(self):
        from app import share
        self.session.share = share.Share(self.session)
        self.session.channel_id = 9
        self.session.closed = False
        self.session.spawned_at = time.monotonic()
        path = os.path.join(self.store_dir, "state.json")

        def publish(store):
            with open(path + ".tmp", "w") as f:
                json.dump(dict(self.state, store_id=store, t=time.time()), f)
            os.replace(path + ".tmp", path)

        url = "/stream/u1/seg/104.ts?ads=marks&t=" + self.mint()
        with mock.patch.object(self.clocks, "loop_state_path", return_value=path), \
                mock.patch.object(self.clocks, "loop_state", wraps=self.clocks.loop_state) as read:
            publish("one")
            self.assertEqual(self.get(url), (200, "SEG104"))
            first = self.session.share.ads
            self.assertEqual(self.session.share.store_id, "one")
            self.assertEqual(self.get(url), (200, "SEG104"))
            self.assertEqual(read.call_count, 1)
            publish("two")
            self.assertEqual(self.get(url), (200, "SEG104"))
            self.assertEqual(read.call_count, 2)
            self.assertEqual(self.session.share.store_id, "two")
            self.assertIsNot(self.session.share.ads, first)
            self.session.spawned_at += 1
            self.assertEqual(self.get(url), (200, "SEG104"))
            self.assertEqual(read.call_count, 3)  # respawned before publishing a replacement file

    def test_marks_follow_the_served_discontinuity_sequence(self):
        from app import share
        self.session.share = share.Share(self.session)
        self.state.update({"from": 2, "dseq": 7, "segs": [[1, 6], [2, 6, 1], [3, 6]]})
        _, variant, _ = self.follow("/stream/u1.m3u8?ads=marks&t=" + self.mint())
        self.assertIn("#EXT-X-DISCONTINUITY-SEQUENCE:8", variant)
        self.assertEqual(self.session.share.ads.windows, {2: (8, 6), 3: (8, 6)})

    def test_app_playlists_get_dates_without_changing_dvr_playlists(self):
        from app import share
        self.session.share = share.Share(self.session)
        self.assertNotIn("#EXT-X-PROGRAM-DATE-TIME:", self.follow("/stream/u1.m3u8")[1])
        muxed = mock.patch.object(servermod.Handler, "_tracks", return_value=([], 0))
        muxed.start()
        self.addCleanup(muxed.stop)
        self.assertIn("#EXT-X-PROGRAM-DATE-TIME:", self.follow("/stream/u1.m3u8?ads=1")[1])
        with remote():
            path = "/stream/u1.m3u8?t=" + self.mint()
            self.assertNotIn("#EXT-X-PROGRAM-DATE-TIME:", self.follow(path)[1])
            _, variant, urls = self.follow(path + "&ads=1")
            self.assertIn("#EXT-X-PROGRAM-DATE-TIME:", variant)
            self.assertTrue(all("ads=1" in url and "t=" in url for url in urls))
            _, variant, urls = self.follow(path + "&ads=marks")
            self.assertNotIn("#EXT-X-PROGRAM-DATE-TIME:", variant)
            self.assertTrue(all("ads=marks" in url for url in urls))

    def test_a_channel_with_its_own_audio_tracks_gets_no_dates(self):
        from app import share
        self.session.share = share.Share(self.session)
        for kind, dated in (("AUDIO", False), ("SUBTITLES", True)):
            line = '#EXT-X-MEDIA:TYPE=%s,GROUP-ID="a",NAME="English, TYPE=AUDIO",URI="https://cdn.example/a.m3u8"' % kind
            for away in (contextlib.nullcontext(), remote()):
                with away, mock.patch.object(servermod.Handler, "_tracks", return_value=([line], 0)):
                    _, variant, urls = self.follow("/stream/u1.m3u8?ads=1&t=" + self.mint())
                self.assertEqual("#EXT-X-PROGRAM-DATE-TIME:" in variant, dated)
                self.assertTrue(all(("ads=1" if dated else "ads=marks") in url for url in urls))

    @mock.patch("app.server.Handler._tracks", return_value=([], 0))
    def test_signed_playlist_selects_its_device_clock_for_ads(self, tracks):
        from app import adbreaks, share
        from tests.test_admarks import picture, tables
        from tests.test_captionlog import batch
        other = mock.Mock(channel_id=9, closed=False, hls_last_seen=1, hls_devices={})
        other.share = share.Share(other)
        self.clocks._sessions.append(other)
        with remote():
            self.follow("/stream/u1.m3u8?ads=1&t=" + self.mint())
            timeline = self.session.share.ads
            timeline.sent(104, tables() + picture(5, more=adbreaks.admarks._sei("a", 4)))
            status, body = self.ask("POST", "/ads", self.token, batch(id="9", stream="hls", at=1,
                                    date=timeline.dates[104] + 1, track=False, lines=[]))
        self.assertEqual(status, 200, body)
        self.assertEqual(body["ads"], [{"start": 0, "end": 4, "by": "source"}])

    def test_a_player_without_headers_plays(self):
        with remote():
            master, _variant, found = self.follow("/stream/u1.m3u8?t=1", self.token)
            self.assertEqual(len({a.partition("?t=")[2] for a in found}), 1)   # segments keep their address
            self.assertEqual([self.get(a) for a in found[1:]], [(200, "INIT"), (200, "SEG104"), (200, "SEG105")])
            token = found[0].partition("?t=")[2]
            again = self.follow("/stream/u1.m3u8?t=" + token)   # an AirPlay receiver given the master itself
            self.assertEqual(again[2], found)
            # A player that sends the header as well gets the same segment addresses.
            self.assertEqual(self.get(found[0], self.token)[1], again[1])
        self.assertNotIn(self.token, master)

    def test_the_sources_own_addresses_are_for_a_machine_at_home(self):
        """A device, an admin's too, gets coax's (app/renditions.py): the source's can have its login in them."""
        own = 'URI="%s"' % urllib.parse.urljoin(BRIDGE_URL, "a0.m3u8")
        admin = self.login("Keith")[1]["token"]
        for place in (remote, contextlib.nullcontext):
            for path, token in (("/stream/u1.m3u8", self.token), ("/stream/u1.m3u8?t=1", admin),
                                ("/stream/u1.m3u8?t=" + self.mint(), None)):
                with place():
                    status, master = self.get(path, token)
                self.assertEqual((status, BRIDGE_URL.rpartition("/")[0] in master, 'AUDIO="aac"' in master),
                                 (200, False, True), path)
                self.assertRegex(master, r'URI="/stream/u1/media/[0-9a-f]{32}\.m3u8%s"'
                                 % (r"\?t=[\w-]+" if "t=" in path else ""))
                self.assertNotIn(admin, master)
        for signs_in in (False, True):   # Channels DVR, which never signs in
            self.store.update(lambda cfg: cfg.update(access={"require_signin_at_home": signs_in}))
            self.assertIn(own, self.get("/stream/u1.m3u8")[1])

    def test_the_route_for_a_player_without_headers(self):
        """An address with its t= in it, HLS or MPEG-TS, before anything is tuned."""
        tuned = []
        self.hub.tune = lambda uuid, *a: (tuned.append(uuid), (None, False))[1]
        with remote():
            status, answer = self.ask("GET", "/channels/9/media-token", self.token)
            self.assertEqual((status, answer["expires_in"]), (200, 6 * 3600))
            self.assertAnswer(answer, "media-token")
            self.assertEqual(tuned, [])
            _master, _variant, found = self.follow("/stream/u1.m3u8?t=" + answer["t"])
            self.assertEqual([self.get(a)[0] for a in found], [200] * 4)
            self.assertEqual(self.get("/stream/u1.ts?t=" + answer["t"])[0], 503)   # let in, and the stub has no line
            self.assertEqual(tuned, ["u1"])
            self.assertEqual(self.get("/stream/u2.ts?t=" + answer["t"])[0], 401)
            self.assertEqual(self.ask("GET", "/channels/77/media-token", self.token)[0], 404)
            self.assertEqual(self.ask("GET", "/channels/9/media-token")[0], 401)
        self.assertEqual(self.ask("GET", "/channels/9/media-token")[0], 400)   # at home, where no address needs one

    def test_only_when_a_device_asks(self):
        with remote():
            status, master = self.get("/stream/u1.m3u8", self.token)
            self.assertEqual((status, "t=" in master), (200, False))
            for path in ("/stream/u1.m3u8?t=1", "/stream/u1.m3u8", "/stream/u1/variant.m3u8?t=1", "/stream/u1/seg/104.ts"):
                self.assertEqual(self.get(path)[0], 401, path)

    def test_at_home_nothing_changes(self):
        for signs_in in (False, True):
            self.store.update(lambda cfg: cfg.update(access={"require_signin_at_home": signs_in}))
            for query in ("", "?t=1", "?t=" + self.mint()[:-9]):   # one that ran out plays on, as any machine
                master, variant, found = self.follow("/stream/u1.m3u8" + query)
                self.assertNotIn("t=", master + variant)
                self.assertEqual([self.get(a)[0] for a in found], [200] * 4)

    def test_it_is_good_for_one_channel_and_nothing_else(self):
        query = "?t=" + self.mint()
        self.assertEqual(self.get("/stream/u1/../../index.html")[0], 200)   # a page, which a prefix would have opened
        with remote():
            self.assertEqual(self.get("/stream/u1/seg/104.ts" + query)[0], 200)
            for path in ("/stream/u2.m3u8", "/stream/u2.ts", "/stream/u2/seg/104.ts", "/stream/u1/../../index.html",
                         "/stream/u1/../u2.ts", "/output/m3u/drm.m3u", "/client/v1/me", "/api/config"):
                self.assertEqual(self.get(path + query)[0], 401, path)
            self.assertEqual(self.request("POST", "/stream/u1.ts" + query)[0], 401)

    def test_ts_and_head(self):
        self.hub.tune = lambda uuid, *a: (None, False)
        with remote():
            self.assertEqual(self.get("/stream/u1.ts?t=" + self.mint())[0], 503)   # let in, and the stub has no line
            self.assertEqual(self.request("HEAD", "/stream/u1.ts?t=" + self.mint())[0], 200)
            self.assertEqual(self.request("HEAD", "/stream/u1.ts")[0], 401)

    def test_a_token_that_is_not_valid(self):
        good, other = self.mint(), base64.b64encode(b"x" * 32).decode()
        bad = [good[:20] + ("A" if good[20] != "A" else "B") + good[21:], good[:-4], good + "%0A", good + "!", "A", "%FF",
               "A" * 80, clientapi.mint(other, self.device_id, "u1"),
               clientapi.mint(self.app.identity["key"], "0" * 16, "u1")]
        with remote():
            for token in bad:
                self.assertEqual(self.get("/stream/u1/seg/104.ts?t=" + token)[0], 401, token)

    def test_one_in_use_when_it_ends_goes_on(self):
        start = time.time()

        def at(seconds, path):
            with remote(), mock.patch.object(clientapi.time, "time", return_value=start + seconds):
                return self.get(path)[0]
        end = clientapi.MEDIA_FOR
        with mock.patch.object(clientapi.time, "time", return_value=start):
            path = "/stream/u1/variant.m3u8?t=" + self.mint()
        self.assertEqual(at(end + 1, path), 401)          # never used before it ended
        self.assertEqual(at(end + 2, path), 401)          # and being refused is no use
        self.assertEqual(at(end - 5, path), 200)
        for later in range(5, 3600, 110):                 # a player asks again and again
            self.assertEqual(at(end + later, path), 200, later)
        self.assertEqual(at(end + later, path.replace("/u1/", "/u2/")), 401)
        self.assertEqual(at(end + later + 121, path), 401)   # stopped, and it is over
        self.assertEqual(at(end + later + 122, path), 401)
        self.assertEqual(at(end - 5, path), 200)
        self.assertEqual(at(end + 5, path), 200)
        self.app.devices.revoke(self.device_id)
        self.assertEqual(at(end + 6, path), 401)

    def test_a_long_mpegts_play_counts_as_in_use(self):
        """One request can outlast the token. Its player reconnects to the same address, also before coax notices that
        the old connection is gone."""
        clock, during, path = [time.time()], [], "/stream/u1.ts?t=" + self.mint()

        def play():
            yield b"x"
            clock[0] += clientapi.MEDIA_FOR + 600
            yield b"x"
            during.append(self.get(path)[0])
        tunes = iter([(types.SimpleNamespace(iter_bytes=play, close=lambda: None, limit=None, limit_by=lambda *a: None), False)])
        self.hub.tune = lambda *a: next(tunes, (None, False))
        with remote(), mock.patch.object(clientapi.time, "time", lambda: clock[0]):
            self.assertEqual(self.get(path), (200, "xx"))
            self.assertEqual((during, self.get(path)[0]), ([503], 503))   # let in, and the stub has no line
            clock[0] += clientapi.MEDIA_GAP + 1
            self.assertEqual(self.get(path)[0], 401)

    def test_a_use_that_waited_for_the_lock_is_not_an_older_one(self):
        uses, clock = clientapi.MediaUses(), [100]

        class Waited(contextlib.nullcontext):   # another request has it for 5 s
            def __enter__(self):
                clock[0] += 5
        uses.lock = Waited()
        with mock.patch.object(clientapi.time, "time", lambda: clock[0]):
            self.assertTrue(uses.allow("t", 1000))
        self.assertEqual(uses.seen, {"t": 105})

    def test_it_ends_with_the_device_and_the_account(self):
        path = "/stream/u1/seg/104.ts?t=" + self.mint()
        with remote():
            self.assertEqual(self.get(path)[0], 200)
            self.app.devices.revoke(self.device_id)
            self.assertEqual(self.get(path)[0], 401)
            self.device_id = self.login()[1]["device_id"]
            path = "/stream/u1/seg/104.ts?t=" + self.mint()
            self.assertEqual(self.get(path)[0], 200)
            self.assertEqual(self.request("GET", "/client/v1/me")[0], 401)
            self.app.users.delete("Sam")   # its device alone is left
            self.assertEqual(self.get(path)[0], 403)

    def test_the_log_never_has_it(self):
        lines, handler = [], logging.Handler()
        handler.emit = lambda record: lines.append(record.getMessage())
        handler.addFilter(main._Redact())
        log, level = servermod.log, servermod.log.level
        log.addHandler(handler)
        log.setLevel(logging.DEBUG)
        try:
            token = self.mint()
            for path in ("/stream/u1.m3u8?t=", "/stream/u1/seg/104.ts?x=1&t="):
                self.assertEqual(self.get(path + token)[0], 200)
        finally:
            log.removeHandler(handler)
            log.setLevel(level)
        text = "\n".join(lines)
        self.assertIn("/stream/u1/seg/104.ts?x=1&t=********", text)
        self.assertNotIn(token, text)


if __name__ == "__main__":
    unittest.main()
