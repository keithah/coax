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
from app import main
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


class ClientApiTests(ClientApiCase):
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
            token = self.app.devices.create("Pat", "Phone", "app", "admin")[1]
            self.assertEqual(self.ask("POST", "/profiles/select", token, {"name": "Sam"})[0], 200)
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
        answer = self.ask("GET", "/capabilities", self.token)[1]
        self.assertEqual(answer, self.fixture("capabilities"))

    def test_epg(self):
        self.app._browser = types.SimpleNamespace(
            programmes=lambda *a: {1: [_prog(1_700_000_000, 1_700_003_600, "News", "Morning", "The news", "1.4")]})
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

    def pick(self, token=None, name="Sam", **more):
        return self.ask("POST", "/profiles/select", token, dict(more, name=name))

    def role_of(self, token):
        return self.ask("GET", "/me", token)[1]["role"]

    def test_the_list(self):
        self.app.users.set_pin("Keith", "246824")
        want = [{"name": "Keith", "role": "admin", "pin": True}, {"name": "Sam", "role": "viewer", "pin": False},
                {"name": "Mia", "role": "manager", "pin": False}]
        status, answer = self.ask("GET", "/profiles")   # at home, nobody signed in
        self.assertEqual((status, answer), (200, want))
        self.assertAnswer(answer, "profiles")
        token = self.login()[1]["token"]
        cookie = "%s=%s" % (auth.COOKIE, self.app.sessions.create("Keith"))
        with remote():
            self.assertEqual(self.ask("GET", "/profiles", token), (200, want))
            for headers in ({}, {"Cookie": cookie}):   # a browser's session is not a device
                self.assertEqual(self.ask("GET", "/profiles", **headers)[0], 401)
                self.assertEqual(self.ask("POST", "/profiles/select", body={"name": "Sam"}, **headers)[0], 401)

    def test_a_pick_at_home_makes_a_home_device(self):
        status, answer = self.pick(name="mia", device_name="Den TV")
        self.assertEqual(status, 200, answer)
        self.assertAnswer(answer, "profiles-select-home")
        self.assertEqual((answer["user"], answer["role"]), ("Mia", "manager"))
        device, = self.app.devices.list()
        self.assertEqual((device["id"], device["user"], device["name"], device["kind"], device["cap"]),
                         (answer["device_id"], "Mia", "Den TV", "home", "admin"))
        self.assertEqual(self.role_of(answer["token"]), "manager")
        row = next(r for r in self.events() if r["event"] == "device_added")
        self.assertEqual((row["user"], row["name"], row["kind"], row["profile"]), ("local", "Den TV", "home", "Mia"))
        self.assertNotIn(answer["token"], json.dumps(self.events()))
        self.assertEqual(self.pick(kind="tv")[0], 200)   # no name: a made-up one
        self.assertEqual(self.app.devices.list("Sam")[0]["kind"], "tv")

    def test_a_pick_that_is_refused_makes_no_device(self):
        self.app.users.set_pin("Keith", "246824")
        for want, args in ((404, {"name": "nobody"}), (404, {"name": None}), (400, {"kind": "fridge"}),
                           (400, {"device_name": "x" * 65}), (403, {"name": "Keith"}), (403, {"name": "Keith", "pin": "1111"}),
                           (403, {"name": "Keith", "pin": 2468})):
            status, answer = self.pick(**args)
            self.assertEqual(status, want, args)
            self.assertAnswer(answer, "error")
        with mock.patch.object(self.app.users, "role", return_value="owner"):   # a stored role coax does not know
            self.assertEqual(self.pick()[0], 403)
        self.assertEqual(self.app.devices.list(), [])
        self.assertEqual(self.pick(name="Keith", pin="246824")[0], 200)

    def test_a_home_device_as_a_viewer(self):
        """Settings > Access: a device made at home without a sign-in is a viewer, unless a PIN says otherwise."""
        before = self.pick(name="Keith")[1]["token"]
        self.store.update(lambda cfg: cfg["access"].pop("home_device_admin"))   # a config from before the switch
        self.assertEqual(self.role_of(self.pick(name="Keith")[1]["token"]), "admin")
        cookie = {name: "%s=%s" % (auth.COOKIE, self.app.sessions.create(name)) for name in ("Keith", "Mia")}
        off = {"access": {"home_device_admin": False}}
        with remote():
            self.assertEqual(self.request("PUT", "/api/config", off, headers={"Cookie": cookie["Mia"]})[0], 200)
            self.assertIsNot(self.store.get()["access"].get("home_device_admin"), False)   # a manager changes nothing here
            self.assertEqual(self.request("PUT", "/api/config", {"access": {"home_device_admin": "no"}},
                                          headers={"Cookie": cookie["Keith"]})[0], 400)
            self.assertEqual(self.request("PUT", "/api/config", off, headers={"Cookie": cookie["Keith"]})[0], 200)
        self.assertEqual(self.store.get()["access"], {"require_signin_at_home": False, "home_device_admin": False})
        for name in ("Keith", "Mia", "Sam"):
            status, answer = self.pick(name=name)
            self.assertEqual((status, answer["role"], self.role_of(answer["token"])), (200, "viewer", "viewer"), name)
        self.assertEqual(self.role_of(before), "admin")   # a device keeps what it was made with
        self.app.users.set_pin("Keith", "246824")
        answer = self.pick(name="Keith", pin="246824")[1]
        self.assertEqual((answer["role"], self.role_of(answer["token"])), ("admin", "admin"))
        self.assertEqual(self.pick(answer["token"], "Mia")[0], 403)   # and the cap is there after it

    def test_a_capped_home_device_goes_back_to_its_own_profile(self):
        self.store.update(lambda cfg: cfg["access"].update(home_device_admin=False))
        self.app.users.add("Ann", PASSWORD)
        token = self.pick(name="Keith")[1]["token"]
        self.assertEqual(self.pick(token, "Sam")[0], 200)
        self.assertEqual(self.pick(token, "Ann")[0], 403)   # another admin's profile
        self.assertEqual(self.ask("GET", "/me", token)[1]["user"], "Sam")
        status, answer = self.pick(token, "keith")
        self.assertEqual((status, answer.get("user"), answer.get("role")), (200, "Keith", "viewer"))
        self.assertEqual(self.role_of(token), "viewer")

    def test_a_device_switches_profile(self):
        token = self.pick(name="Keith")[1]["token"]
        with remote():
            status, answer = self.pick(token, "sam", device_name="ignored")
            self.assertEqual(status, 200, answer)
            self.assertAnswer(answer, "profiles-select-device")
            self.assertEqual((answer["user"], answer["role"]), ("Sam", "viewer"))
            self.assertEqual(self.role_of(token), "viewer")
            self.assertEqual(self.pick(token, "Keith")[0], 200)   # its cap is still admin
            self.assertEqual(self.role_of(token), "admin")
        self.assertEqual(len(self.app.devices.list()), 1)

    def test_only_a_pin_takes_a_device_above_its_cap(self):
        self.app.users.add("Pat", PASSWORD, "recorder")
        token = self.login("Mia")[1]["token"]   # capped at manager
        with remote():
            self.assertEqual(self.pick(token, "Keith")[0], 403)
            self.assertEqual(self.ask("GET", "/me", token)[1]["user"], "Mia")
            self.app.users.set_pin("Keith", "246824")
            self.assertEqual(self.pick(token, "Keith")[0], 403)
            self.assertEqual(self.pick(token, "Keith", pin="135713")[0], 403)
            self.assertEqual(self.ask("GET", "/me", token)[1]["user"], "Mia")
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
            self.assertEqual(self.pick(token, "Ann")[0], 403)
            self.assertEqual(self.pick(token, "Keith")[0], 403)

    def test_a_switch_without_a_pin_does_not_own_the_account(self):
        self.app.users.add("Kid", PASSWORD, "viewer")
        sam, kid = self.login()[1]["token"], self.login("Kid", device_name="Kid's phone")[1]
        ask = lambda method, path, body=None: self.request(   # noqa: E731
            method, path, body, headers={"Authorization": "Bearer " + sam})[0]
        with remote():
            self.assertEqual(self.pick(sam, "Kid")[0], 200)
            for method, path, body in (("PUT", "/api/users/Kid/pin", {"pin": "1111"}), ("DELETE", "/api/users/Kid/pin", None),
                                       ("PUT", "/api/devices/" + kid["device_id"], {"name": "x"}),
                                       ("DELETE", "/api/devices/" + kid["device_id"], None)):
                self.assertEqual(ask(method, path, body), 403, path)
            self.assertEqual(self.ask("GET", "/me", kid["token"])[0], 200)
            self.app.users.set_pin("Kid", "246824")
            self.assertEqual(self.pick(sam, "Kid", pin="246824")[0], 200)
            self.assertEqual(ask("PUT", "/api/users/Kid/pin", {"pin": "135713"}), 200)   # it typed the PIN
            self.assertEqual(ask("PUT", "/api/users/Kid/pin", {"pin": "246824"}), 403)   # that PIN is gone
            self.assertEqual(self.pick(sam, "Sam")[0], 200)
            self.assertEqual(ask("PUT", "/api/users/Sam/pin", {"pin": "1111"}), 200)   # its own account

    def test_a_tv_linked_by_a_device_a_pin_lifted_ends_as_that_device_does(self):
        self.app.users.set_pin("Keith", "246824")
        token = self.login("Sam")[1]["token"]   # capped at viewer
        self.assertEqual(self.pick(token, "Keith", pin="246824")[1]["role"], "admin")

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
        self.assertEqual(self.pick(tvs[1], "Mia")[0], 403)   # its own cap is the phone's
        self.app.users.set_pin("Keith", "999999")
        self.assertEqual([self.role_of(t) for t in tvs + [token]], ["viewer"] * 5)
        self.assertEqual(self.pick(tvs[2], "Keith", pin="999999")[1]["role"], "admin")   # typed on the TV itself
        self.assertEqual(self.request("DELETE", "/api/users/Sam")[0], 200)
        self.assertEqual([self.ask("GET", "/me", t)[0] for t in tvs + [token]], [401] * 5)

    def test_an_account_deleted_during_the_pick_gets_no_device(self):
        create = self.app.devices.create

        def slow(*args, **kwargs):
            made = create(*args, **kwargs)
            self.app.users.delete("Sam")
            return made
        with mock.patch.object(self.app.devices, "create", slow):
            self.assertEqual(self.pick()[0], 403)
        self.assertEqual(self.app.devices.list(), [])

    def test_wrong_pins_are_limited(self):
        self.app.users.set_pin("Keith", "246824")
        self.app.users.set_pin("Sam", "1111")
        for i in range(auth.FAIL_LIMIT):   # no reset by a right PIN, a sign-in, a new device or a pick without one
            token = self.pick(name="Mia")[1]["token"]
            self.assertEqual(self.pick(name="Sam", pin="1111")[0], 200)
            self.assertEqual(self.login("Keith")[0], 200)
            self.assertEqual(self.pick(i % 2 and token or None, "Keith", pin="%04d" % i)[0], 403)
            self.assertEqual(self.pick(token, "Keith")[0], 403)   # asking without a PIN is no guess
        self.assertEqual(self.pick(name="Keith", pin="246824")[0], 429)
        self.assertEqual(self.pick(token, "Keith", pin="246824")[0], 429)
        self.assertEqual(self.pick(name="Mia")[0], 200)
        self.assertEqual(self.login("Keith")[0], 200)   # the password sign-in has its own limit
        failed = [r for r in self.events() if r["event"] == "login_failed"]
        self.assertEqual({(r["name"], r["pin"]) for r in failed}, {("Keith", True)})
        self.assertEqual(len(failed), auth.FAIL_LIMIT)
        self.assertNotIn("246824", json.dumps(self.events()))

    def test_wrong_pins_follow_the_device_to_another_address(self):
        self.app.users.set_pin("Keith", "246824")
        token = self.pick(name="Mia")[1]["token"]
        for _ in range(auth.FAIL_LIMIT):
            self.assertEqual(self.pick(token, "Keith", pin="135713")[0], 403)
        self.app.pin_fails.clear("127.0.0.1")
        for _ in range(auth.FAIL_LIMIT + 1):
            self.assertEqual(self.pick(token, "Keith", pin="246824")[0], 429)
        self.assertEqual(self.pick(name="Keith", pin="246824")[0], 200)   # what it was refused never locks its address

    def test_wrong_pins_follow_the_account_and_the_profile(self):
        """From new devices of one account, each at an address of its own, then from another account."""
        self.app.users.set_pin("Keith", "246824")
        self.app.users.add("Kid", PASSWORD, "viewer")
        self.app.users.set_pin("Kid", "1111")

        def guess(user, pin, name="Keith"):
            self.app.pin_fails.clear("127.0.0.1")
            return self.pick(self.login(user)[1]["token"], name, pin=pin)[0]
        self.assertEqual([guess("Sam", "135713") for _ in range(auth.FAIL_LIMIT)], [403] * auth.FAIL_LIMIT)
        self.assertEqual(guess("Sam", "246824"), 429)
        self.assertEqual(guess("Sam", "1111", "Kid"), 429)    # the account
        self.assertEqual(guess("Mia", "246824"), 429)           # the profile
        self.assertEqual(guess("Mia", "1111", "Kid"), 200)
        self.assertEqual(self.pick(name="Keith", pin="246824")[0], 200)   # at home without a sign-in only the address counts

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
            stored = next(u for u in json.load(handle) if u["name"] == "Sam")["pin"]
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
        next(u for u in users if u["name"] == "Rae").pop("pin_digits")   # a length coax does not know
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
            cookie = "%s=%s" % (auth.COOKIE, self.app.sessions.create(user))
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
               "/livetv/nope.xml", "/hdhr/main/discover.json", "/discover.json", "/vod/p1/m/7.mkv", "/player_api.php?username=x&password=y", "/get.php?username=x&password=y",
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
        sam = {"Cookie": "%s=%s" % (auth.COOKIE, self.app.sessions.create("Sam"))}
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

    def test_the_sources_own_addresses_with_a_login_are_an_admins(self):
        """One without a login is everyone's: a channel whose sound is a separate track would else be silent."""
        own = 'URI="%s"' % urllib.parse.urljoin(BRIDGE_URL, "a0.m3u8")
        with remote():
            self.assertIn(own, self.get("/stream/u1.m3u8?t=1", self.token)[1])
        # The folder the rendition is in, standing for a login in the provider's address.
        self.store.update(lambda cfg: cfg["providers"][0].update(
            lines=[{"id": "l1", "username": "fc", "password": "channel-x"}]))
        admin = self.login("Keith")[1]["token"]
        with remote():
            master = self.get("/stream/u1.m3u8?t=1", admin)[1]
            self.assertIn(own, master)
            self.assertNotIn(admin, master)
            self.assertRegex(master, r"variant\.m3u8\?t=")   # and none of them gets coax's token
            self.assertNotRegex(master, r"a0\.m3u8\?")
            for path, token in (("/stream/u1.m3u8", self.token), ("/stream/u1.m3u8?t=1", self.token),
                                ("/stream/u1.m3u8?t=" + self.mint(), None)):
                status, master = self.get(path, token)
                self.assertEqual((status, "EXT-X-MEDIA" in master, "AUDIO=" in master), (200, False, False), path)
        for signs_in in (False, True):   # Channels DVR, which never signs in
            self.store.update(lambda cfg: cfg.update(access={"require_signin_at_home": signs_in}))
            self.assertIn(own, self.get("/stream/u1.m3u8")[1])

    def test_a_login_of_any_name_in_the_playlist_address_is_an_admins(self):
        for address, uri, seen in (("user=bobuser&pass=s3cretpw", "/live/bobuser/s3cretpw/a0.m3u8", False),
                                   ("token=s3cretpw99", "/a0.m3u8?token=s3cretpw99", False),
                                   ("api_key=s3cretpw99", "/a0.m3u8?api_key=s3cretpw99", False),
                                   ("token=s3cretpw99", "/a0.m3u8?token=of-the-cdn", True)):   # dropped, the channel plays silent
            with self.subTest(uri=uri):
                self.store.update(lambda cfg: cfg["providers"][0].update(m3u_url="http://list.example/get?" + address))
                self.app._hls_subs_cache = {}
                text = '#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aac",NAME="English",URI="%s"\n#EXT-X-STREAM-INF:BANDWIDTH=1\nv.m3u8\n' % uri
                net.get.return_value.iter_content.side_effect = lambda *a, **k: iter([text.encode()])
                with remote():
                    status, master = self.get("/stream/u1.m3u8", self.token)
                self.assertEqual((status, uri in master), (200, seen))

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
        tunes = iter([(types.SimpleNamespace(iter_bytes=play, close=lambda: None), False)])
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
            self.assertEqual(self.get(path)[0], 401)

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
