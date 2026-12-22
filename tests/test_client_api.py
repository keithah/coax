"""The client API (/client/v1), against the real HTTP server. tests/fixtures/clientapi holds one recorded answer per
request; the client repos copy them, so a live answer must have exactly their keys."""
import base64
import json
import os
import re
import shutil
import stat
import tempfile
import types
import unittest
from unittest import mock

from app import VERSION
from app import audit
from app import auth
from app import clientapi
from app import server as servermod
from tests.test_auth_server import remote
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


class ClientApiTests(ApiTestCase):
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
            return {k: shape(v) for k, v in value.items()} if isinstance(value, dict) else type(value)
        self.assertEqual(shape(answer), shape(want))

    def test_server_is_open(self):
        with remote():
            status, answer = self.ask("GET", "/server")
        self.assertEqual(status, 200)
        self.assertAnswer(answer, "server")
        self.assertEqual(answer, {"id": clientapi.identity(self.store.data_dir)["id"], "name": answer["name"], "version": VERSION,
                                  "api": 1, "accounts": True, "signin_at_home": False, "link": True, "remote_url": ""})
        self.assertTrue(answer["name"].startswith("Coax "))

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
            "id": answer["device_id"], "name": "Sam's phone", "kind": "app"}}))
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


if __name__ == "__main__":
    unittest.main()
