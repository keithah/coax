import copy
import http.client
import json
import os
import re
import shutil
import tempfile
import time
import types
import unittest
import urllib.parse
from unittest import mock

from app import auth
from app import channels_dvr
from app import dvrmon
from app import server as servermod
from app.providers import vod as vodcat
from tests.test_auth_server import remote
from tests.test_dvr_collections import FakeCall
from tests.test_ondemand import FakeCatalogs, FakeLibrary
from tests.test_pvr_api import PvrCase, _channel
from tests.test_server_api import ApiTestCase


class RoleOrderTests(unittest.TestCase):
    def test_role_at_least(self):
        for i, role in enumerate(auth.ROLES):
            self.assertEqual([auth.role_at_least(role, m) for m in auth.ROLES], [n <= i for n in range(4)], role)
        for role in (None, "", "owner", "Admin", ["admin"]):   # unknown: below viewer
            self.assertFalse(auth.role_at_least(role, "viewer"), role)
        with self.assertRaises(ValueError):                    # a mistyped minimum never lets anyone in
            auth.role_at_least("admin", "owner")


class UserRoleTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = os.path.join(self.dir, "users.json")
        self.users = auth.Users(self.dir)

    def write(self, *users):
        with open(self.path, "w") as handle:
            json.dump(list(users), handle)

    def test_an_account_from_before_roles_is_admin(self):
        self.write({"name": "Keith", "hash": "scrypt$x"})
        self.assertEqual(self.users.role("KEITH"), "admin")
        self.assertIsNone(self.users.role("nobody"))
        with self.assertRaises(ValueError):   # and it is the last admin
            self.users.set_role("Keith", "viewer")
        self.assertEqual(self.users.role("Keith"), "admin")

    def test_a_stored_role_coax_does_not_know_is_no_access(self):
        self.write({"name": "Keith", "hash": "scrypt$x", "role": "owner"}, {"name": "Sam", "hash": "scrypt$x", "role": None})
        for name in ("Keith", "Sam"):
            self.assertFalse(auth.role_at_least(self.users.role(name), "viewer"), name)

    def test_add_and_set_each_role(self):
        self.users.add("Keith", "s3cret-pass")
        self.assertEqual(self.users.role("Keith"), "admin")
        self.users.add("Sam", "other-pass", "viewer")
        self.assertEqual(self.users.role("sam"), "viewer")
        for role in auth.ROLES:
            self.assertEqual(self.users.set_role("SAM", role), "Sam")   # the stored name, to end its sessions
            self.assertEqual(auth.Users(self.dir).role("Sam"), role)
        self.assertEqual(self.users.check("Sam", "other-pass"), "Sam")
        self.assertEqual(self.users.list(), ["Keith", "Sam"])

    def test_unknown_role_or_account_rejected(self):
        self.users.add("Keith", "s3cret-pass")
        self.users.add("Sam", "other-pass", "viewer")
        for role in ("owner", "", None, "Admin"):
            with self.assertRaises(ValueError):
                self.users.set_role("Sam", role)
            with self.assertRaises(ValueError):
                self.users.add("Pat", "third-pass", role)
        with self.assertRaisesRegex(ValueError, "no account"):   # the server answers 404 by this wording
            self.users.set_role("nobody", "viewer")
        self.assertEqual((self.users.list(), self.users.role("Sam")), (["Keith", "Sam"], "viewer"))

    def test_the_last_admin_stays(self):
        self.users.add("Keith", "s3cret-pass")
        self.users.add("Sam", "other-pass", "manager")
        for call in (lambda: self.users.set_role("keith", "manager"), lambda: self.users.delete("keith")):
            with self.assertRaisesRegex(ValueError, "only admin"):
                call()
        self.users.set_role("Keith", "admin")   # no change is not a demotion
        self.assertEqual(self.users.role("Keith"), "admin")
        self.users.set_role("Sam", "admin")     # with a second admin both are allowed
        self.users.set_role("Keith", "viewer")
        self.users.delete("Keith")
        self.assertEqual(self.users.list(), ["Sam"])
        self.users.delete("Sam")                # the only account: coax is as before the first one
        self.assertTrue(self.users.none_made())

    def test_the_first_account_is_an_admin(self):
        for role in auth.ROLES[:-1]:
            with self.assertRaisesRegex(ValueError, "first account"):
                self.users.add("Sam", "other-pass", role)
        self.assertTrue(self.users.empty())
        self.users.add("Keith", "s3cret-pass", "admin")
        self.users.add("Sam", "other-pass", "viewer")

    def test_detail_never_has_a_hash(self):
        self.users.add("Keith", "s3cret-pass")
        self.users.add("Sam", "other-pass", "viewer")
        self.users.new_app_password("Sam")
        self.assertEqual([(u["name"], u["role"], u["app"], u["pin"]) for u in self.users.detail()],
                         [("Keith", "admin", False, False), ("Sam", "viewer", True, False)])
        self.assertNotIn("scrypt", json.dumps(self.users.detail()))


# The spec's role table (docs/superpowers/specs/2026-12-22-coax-clients-design.md, Roles): the least role, then requests.
MATRIX = {
    "viewer": [
        "GET /api/guide", "GET /api/guide/grid", "GET /api/guide/watch", "GET /api/watch", "GET /api/watch.m3u",
        "GET /api/watch/abcdefgh", "POST /api/watch/abcdefgh/stop", "GET /api/version", "GET /api/languages",
        "GET /stream/abc.ts", "GET /output/m3u/main.m3u", "GET /hdhr/main/lineup.json",
        "GET /livetv/main.m3u", "GET /vod/p1/m/7.mkv", "GET /api/devices", "PUT /api/devices/abc",
        "GET /client/v1/me", "PUT /client/v1/me", "PUT /client/v1/me/password", "POST /client/v1/logout",
        "GET /api/welcome", "POST /client/v1/me/app-password", "DELETE /client/v1/me/app-password", "GET /client/v1/profiles", "POST /client/v1/profiles/select",
        "POST /client/v1/profiles", "PUT /client/v1/profiles/p_1", "DELETE /client/v1/profiles/p_1",
        "POST /client/v1/link/approve", "GET /client/v1/favorites", "POST /client/v1/favorites", "GET /client/v1/notifications",
        "POST /client/v1/notifications/read", "POST /client/v1/notifications/clear",
        "POST /client/v1/notifications/1/dismiss", "GET /client/v1/lineups", "GET /client/v1/lineups/main/channels",
        "GET /client/v1/lineups/main/epg", "GET /client/v1/channels/1/media-token", "GET /client/v1/capabilities", "GET /client/v1/drm/1/widevine/manifest",
        "GET /client/v1/drm/1/fairplay/certificate", "POST /client/v1/drm/1/fairplay/license",
        # A t= is a viewer; without one the handler reads any recording (tests/test_recordings_playback.py).
        "GET /client/v1/recordings/%s/widevine/v0.m3u8" % ("0" * 32), "GET /client/v1/recordings/%s/files/v0-1.mp4" % ("0" * 32),
        "GET /client/v1/recordings", "PUT /client/v1/recordings/%s/position" % ("0" * 32),
        "GET /client/v1/recordings/%s/widevine/master.m3u8" % ("0" * 32),
        "GET /client/v1/recordings/%s/play" % ("0" * 32),
        "GET /client/v1/recordings/%s/fairplay/certificate" % ("0" * 32),
        "POST /client/v1/recordings/%s/fairplay/license" % ("0" * 32),
        "PUT /api/users/Sam/pin", "DELETE /api/users/Sam/pin",   # its own; an admin any (tests/test_client_api.py)
        "DELETE /api/devices/abc"],         # its own devices only (tests/test_devices.py)
    "recorder": [   # a stop and a delete are its own; an admin any (tests/test_recordings_api.py)
        "POST /client/v1/recordings", "DELETE /client/v1/recordings/" + "0" * 32,
        "POST /client/v1/recordings/%s/stop" % ("0" * 32)],
    "manager": [
        "GET /api/status", "GET /api/log", "POST /api/status/stop", "POST /api/channels/1/switch",
        "POST /api/channels/1/feed", "POST /api/channels/1/unblock", "POST /api/dvr/monitor/stop",
        "GET /api/config", "PUT /api/config", "GET /api/providers", "PUT /api/providers/p1", "POST /api/channels",
        "PUT /api/channels/1", "POST /api/lineups", "PUT /api/lineups/main", "POST /api/guide/add", "GET /api/sports",
        "POST /api/sports/guide", "POST /api/sports/record", "PUT /api/suggestions", "POST /api/automatch/start",
        "POST /api/notifications/clear", "POST /client/v1/notifications/1/undo", "GET /api/reports",
        "POST /api/reports/0123456789abcdef0123456789abcdef/posted",
        "GET /api/egress", "POST /api/lineups/main/dvr",
        "GET /api/guide/zap2it", "GET /api/guide/zap2it/providers",   # a lineup's key holds the postal code
        "POST /api/lineups/main/jellyfin", "GET /api/backups", "POST /api/backups"],
    "admin": [
        "POST /api/egress/test", "POST /api/egress/endpoint/test", "POST /api/egress/apply",   # provider logins go there
        "DELETE /api/channels/1", "POST /api/channels/bulk-delete", "POST /api/notifications", "DELETE /api/notifications/1", "DELETE /api/lineups/main",
        "DELETE /api/providers/p1", "DELETE /api/reports/0123456789abcdef0123456789abcdef",
        "DELETE /api/xmltv/sources/x1", "DELETE /api/backups/config-1.json",
        "POST /api/backups/config-1.json/restore",
        "GET /api/backups/config-1.json",       # the whole config, provider logins included
        "GET /api/users", "POST /api/users", "PUT /api/users/Sam", "DELETE /api/users/Sam",
        "PUT /api/users/Sam/role", "GET /api/invites", "POST /api/invites", "DELETE /api/invites/0123456789ab",
        "POST /api/invites/0123456789ab/email",
        "POST /api/users/Sam/app-password", "DELETE /api/users/Sam/app-password", "GET /api/audit",
        "GET /api/log/download", "GET /api/tunnel", "PUT /api/tunnel", "POST /api/tunnel/test",
        "POST /api/tunnel/connect", "POST /api/mail/test", "POST /api/dvr/maintenance/scan", "POST /api/dvr/clients/remove",
        "POST /api/dvr/jobs/cancel", "POST /api/dvr/backups/create", "POST /api/dvr/backups/delete",
        "POST /api/dvr/backups/restore", "GET /api/dvr/backups/download", "POST /api/plex/connect",
        "GET /api/plex/connect/abc", "POST /api/plex/disconnect", "POST /api/jellyfin/connect",
        "GET /api/jellyfin/connect/abc", "POST /api/jellyfin/disconnect", "POST /api/jellyfin/remove",
        "POST /api/emby/remove", "POST /api/lineups/main/jellyfin/remove", "POST /api/lineups/main/emby/remove"],
}
MACHINE = ("/stream/", "/output/", "/hdhr/", "/livetv/", "/vod/", "/internal/")


class RouteRoleTests(ApiTestCase):
    def ask(self, line, user=None):
        """(status, answer) of "METHOD /path", signed in as user."""
        method, path = line.split()
        headers = {"Cookie": "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of(user)))} if user else {}
        return self.request(method, path, headers=headers)[:2]

    def accounts(self):
        self.app.users.add("Keith", "s3cret-pass")
        for role in auth.ROLES:
            self.app.users.add(role, "s3cret-pass", role)

    def stub_handlers(self, *names):
        """Answer without running the handler: this is about who may ask, and nothing here may leave the machine."""
        ran = []
        for name in names or {route[2] for route in servermod.Handler.ROUTES}:
            patch = mock.patch.object(servermod.Handler, name, lambda self, *args, name=name: ran.append(name) or {})
            patch.start()
            self.addCleanup(patch.stop)
        return ran

    def test_every_route_has_a_role(self):
        for method, pattern, name, role in servermod.Handler.ROUTES:
            with self.subTest(method=method, route=pattern):
                self.assertIn(role, auth.ROLES + ("open", "machine"))
                machine = pattern.startswith(MACHINE) or pattern in (servermod.HDHR_ROOT, servermod.XC_LIVE) \
                    or pattern.replace("\\", "") in servermod.XC_PATHS
                self.assertEqual(role == "machine", machine)
                self.assertEqual(role == "open", pattern in servermod.OPEN_PATHS)
                if method == "DELETE" and name not in ("h_devices_revoke", "h_users_pin_clear",
                                                      "h_client_recordings_delete", "h_client_profile_delete",
                                                      "h_client_app_password_revoke"):   # its own
                    self.assertEqual(role, "admin")

    def test_each_role_can_do_what_the_table_says(self):
        self.accounts()
        self.stub_handlers()
        with remote():
            for need, lines in MATRIX.items():
                for line in lines:
                    self.assertEqual(self.ask(line)[0], 401, line)
                    for role in auth.ROLES:
                        status, answer = self.ask(line, role)
                        want = 200 if auth.role_at_least(role, need) else 403
                        self.assertEqual(status, want, "%s as %s" % (line, role))
                        if status == 403:
                            self.assertEqual(answer, {"error": "your account cannot do this"})

    def test_a_refused_request_never_runs_its_handler(self):
        self.accounts()
        ran = self.stub_handlers("h_config_get", "h_config_put")
        with remote():
            for method in ("GET", "PUT"):
                self.assertEqual(self.ask(method + " /api/config", "viewer")[0], 403)
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
            self.addCleanup(conn.close)
            conn.request("HEAD", "/api/config",
                         headers={"Cookie": "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of("viewer")))})
            self.assertEqual(conn.getresponse().status, 403)
        self.assertEqual(ran, [])

    def test_a_role_change_counts_from_the_next_request(self):
        self.accounts()
        with remote():
            self.assertEqual(self.ask("GET /api/config", "manager")[0], 200)
            self.app.users.set_role("manager", "viewer")
            self.assertEqual(self.ask("GET /api/config", "manager")[0], 403)

    def test_a_stored_role_coax_does_not_know_is_refused(self):
        self.accounts()
        self.stub_handlers()
        with open(self.app.users.path) as handle:
            users = json.load(handle)
        next(u for u in users if u["name"] == "viewer")["role"] = "owner"
        with open(self.app.users.path, "w") as handle:
            json.dump(users, handle)
        with remote():
            for line in ("GET /api/version", "GET /stream/abc.ts", "GET /api/config"):
                self.assertEqual(self.ask(line, "viewer")[0], 403, line)
            self.assertEqual(self.ask("GET /api/auth/me", "viewer")[0], 200)

    def test_a_route_without_a_role_is_refused(self):
        ran = self.stub_handlers("h_version")
        for role in (None, "owner"):
            compiled = [("GET", re.compile("^/api/version$"), "h_version", role)]
            with mock.patch.object(servermod.Handler, "COMPILED", compiled), self.assertLogs("coax", "ERROR") as logs:
                self.assertEqual(self.ask("GET /api/version")[0], 500)
            self.assertIn("no role", logs.output[0])
        self.assertEqual(ran, [])

    def test_home_does_everything_without_an_account(self):
        def sweep():
            for need, lines in MATRIX.items():
                for line in lines:
                    self.assertEqual(self.ask(line)[0], 200, line)
            self.assertEqual(self.ask("GET /internal/channels/1")[0], 200)
        self.assertEqual(self.ask("GET /api/auth/me")[1],
                         {"user": "local", "role": "admin", "local": True, "accounts": False})
        self.stub_handlers()
        sweep()
        self.accounts()   # nor do accounts change anything at home, whatever cookie the browser holds
        sweep()
        self.assertEqual(self.ask("GET /api/config", "viewer")[0], 200)

    def test_an_xtream_codes_app_needs_no_session(self):
        self.stub_handlers()
        with remote():
            for path in servermod.XC_PATHS + ("/live/u/p/1.ts",):
                self.assertEqual(self.ask("GET " + path)[0], 200, path)

    def test_me_names_the_role(self):
        self.accounts()
        with remote():
            self.assertIsNone(self.ask("GET /api/auth/me")[1]["role"])
            for role in auth.ROLES:
                self.assertEqual(self.ask("GET /api/auth/me", role)[1]["role"], role)
            self.assertEqual(self.ask("GET /api/auth/me", "Keith")[1]["role"], "admin")


LOGIN, PASSWORD = "cat-lover-77", "hunter2-meow"
SOURCE_URL = "http://panel.example/xmltv.php?username=%s&password=%s" % (LOGIN, PASSWORD)


class ManagerTests(ApiTestCase):
    """What an account below admin sees and can save of the provider logins and the other admin settings."""

    def setUp(self):
        super().setUp()
        self.app.users.add("Keith", "s3cret-pass")
        self.app.users.add("Mia", "s3cret-pass", "manager")
        self.xtream = self.add_provider(server="http://panel.example:8080", xmltv_url=SOURCE_URL, lines=[
            {"username": LOGIN, "password": PASSWORD, "max_streams": 1, "name": "One"}])
        self.m3u = self.add_provider(name="List", type="m3u", server="", lines=[
            {"name": "Two", "search": "/a/", "replace": "/%s/%s/" % (LOGIN, PASSWORD)}],
            m3u_url="http://%s:%s@list.example/%s/%s/get.m3u" % (LOGIN, PASSWORD, LOGIN, PASSWORD))

        def mutate(cfg):
            cfg["xmltv_sources"] = [{"id": "x1", "name": "Panel guide", "url": SOURCE_URL, "refresh_hours": 24},
                                    {"id": "x2", "name": "Open guide", "url": "http://open.example/a/guide.xml", "refresh_hours": 24}]
            cfg["channels"] = [{"id": 1, "name": "Raccoon Network HD"}, {"id": 2, "name": "Cat Courtroom"}]
            cfg["lineups"].append({"id": "den", "name": "Den", "channels": [1]})
            cfg["tunnel"].update(mode="free", api_token="cf-token")
            cfg["jellyfin"].update(url="http://jf.example:8096", api_key="jf-key", token="jf-token", user="keith")
            cfg["emby"].update(url="http://emby.example:8096", api_key="emby-key")
            cfg["plex"].update(identity_url="http://plex.example:33400")
            cfg["access"] = {"require_signin_at_home": True}
        self.store.update(mutate)

    def ask(self, method, path, body=None, user="Mia"):
        with remote():
            return self.request(method, path, body,
                                headers={"Cookie": "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of(user)))})[:2]

    def refused(self, method, path, body, why):
        before = self.store.snapshot()
        status, answer = self.ask(method, path, body)
        self.assertEqual(status, 403, answer)
        self.assertIn(why, answer["error"])
        self.assertEqual(self.store.snapshot(), before)

    def test_a_manager_never_sees_a_login(self):
        for path in ("/api/config", "/api/providers", "/api/providers/p1", "/api/providers/p2", "/api/xmltv/sources",
                     "/api/status", "/api/log", "/api/egress", "/api/guide/sources", "/api/channels", "/api/lineups"):
            status, answer = self.ask("GET", path)
            self.assertEqual(status, 200, path)
            for secret in (LOGIN, PASSWORD, "jf-key", "jf-token", "emby-key", "cf-token"):
                self.assertNotIn(secret, json.dumps(answer), path)
        cfg = self.ask("GET", "/api/config")[1]
        self.assertTrue(cfg["logins_hidden"])
        for provider in cfg["providers"] + self.ask("GET", "/api/providers")[1]["providers"]:
            self.assertTrue(provider["logins_hidden"])
            for line in provider["lines"]:
                self.assertFalse({"username", "password", "search", "replace"} & set(line))
        self.assertEqual(self.ask("GET", "/api/providers/p1")[1]["server"], "http://panel.example:8080")
        self.assertEqual([x["url"] for x in cfg["xmltv_sources"]],
                         ["http://panel.example", "http://open.example"])

    def test_a_manager_never_sees_a_login_in_a_stream_or_channel(self):
        url = "http://list.example/live/%s/%s/77.ts" % (LOGIN, PASSWORD)   # an M3U entry without a name is named by it
        logo = "http://list.example/logo.png?username=%s&password=%s" % (LOGIN, PASSWORD)
        catalog = {"streams": [{"stream_id": "77", "name": url, "group": "Cats " + url, "logo": logo, "tvg_id": ""},
                               {"stream_id": "78", "name": "Cat Courtroom", "group": "US", "logo": "http://a.example/c.png", "tvg_id": ""}],
                   "groups": ["US"]}
        self.stubs["app.providers.catalog"].next_catalog = catalog
        self.stubs["app.providers.catalog"].refresh({"id": "p2"})
        self.app.catalogs.invalidate("p2")
        stored = {"name": url, "group": url, "logo": logo}
        self.store.update(lambda cfg: cfg["channels"][0].update(stored, streams=[{"provider": "p2", "stream_id": "77"}]))
        path = "/api/catalog/streams?all_groups=1&provider=p2"
        rows = self.ask("GET", path)[1]["items"]
        self.assertEqual([(r["name"], r["group"], r["logo"]) for r in rows],
                         [("Stream 77", "Cats", ""), ("Cat Courtroom", "US", "http://a.example/c.png")])
        for q, found in ((LOGIN, 0), (PASSWORD[:4], 0), ("77.ts", 0), ("courtroom", 1), ("77", 1)):   # nor by asking for it
            self.assertEqual(self.ask("GET", path + "&q=" + q)[1]["total"], found, q)
        channel = self.ask("GET", "/api/channels/1")[1]
        self.assertEqual([channel[k] for k in ("name", "group", "logo")], ["Channel 1", "", ""])
        self.assertEqual([channel["streams"][0][k] for k in ("name", "group")], ["Stream 77", "Cats"])
        for answer in (channel, self.ask("GET", "/api/channels")[1]):
            self.assertNotIn(PASSWORD, json.dumps(answer))
        # The dialog sends every field back: what was hidden stays as stored, what was typed is saved.
        body = {"name": "Channel 1", "group": "Cats", "logo": "", "number": "5"}
        self.assertEqual(self.ask("PUT", "/api/channels/1", body)[0], 200)
        saved = self.store.get()["channels"][0]
        self.assertEqual([saved[k] for k in ("name", "group", "logo", "number")], [url, "Cats", logo, "5"])
        self.assertEqual(self.ask("GET", path + "&q=" + LOGIN, user="Keith")[1]["items"][0]["name"], url)
        self.assertEqual(self.ask("GET", "/api/channels/1", user="Keith")[1]["name"], url)

    def test_a_manager_never_sees_a_login_in_channels_dvrs_files(self):
        self.store.update(lambda cfg: cfg["channels_dvr"].update(url="http://dvr.example:8089"))
        url = "http://panel.example/live/%s/%s/77.ts" % (LOGIN, PASSWORD)
        rows = [{"id": "5", "title": url, "path": "TV/Raccoon.mpg", "size": 7, "airing": {"tags": [url, "HD"]}}]
        with mock.patch.object(channels_dvr, "_call", lambda *a, **k: rows):
            for path in ("trash", "missing", "frames"):
                self.assertEqual(self.ask("GET", "/api/dvr/" + path), (200, [
                    {"id": "5", "title": "", "path": "TV/Raccoon.mpg", "size": 7, "airing": {"tags": ["", "HD"]}}]), path)
                self.assertEqual(self.ask("GET", "/api/dvr/" + path, user="Keith"), (200, rows), path)

    def test_an_admin_still_sees_them(self):
        self.store.update(lambda cfg: cfg["access"].update(require_signin_at_home=False))   # one asks from home, not signed in
        for status, provider in (self.ask("GET", "/api/providers/p1", user="Keith"), self.request("GET", "/api/providers/p1")[:2]):
            self.assertEqual((status, provider["lines"][0]["username"], provider["lines"][0]["password"]),
                             (200, LOGIN, "********"))
            self.assertNotIn("logins_hidden", provider)
        self.assertEqual(self.request("GET", "/api/xmltv/sources")[1]["sources"][0]["url"], SOURCE_URL)

    def test_a_managers_save_keeps_the_logins(self):
        before = self.store.snapshot()
        for pid in ("p1", "p2"):   # what it was shown, sent back with an edit and a login of its own
            body = self.ask("GET", "/api/providers/" + pid)[1]
            body["name"] += "!"
            body["lines"][0].update(username="evil", password="evil", search="x", replace="http://evil.example", max_streams=3)
            status, answer = self.ask("PUT", "/api/providers/" + pid, body)
            self.assertEqual(status, 200, answer)
            self.assertNotIn(PASSWORD, json.dumps(answer))
        self.assertEqual(self.ask("PUT", "/api/providers/p1", {"refresh_hours": 6})[0], 200)
        for old, new in zip(before["providers"], self.store.get()["providers"]):
            self.assertEqual(new["name"], old["name"] + "!")
            self.assertEqual(new["lines"], [dict(old["lines"][0], max_streams=3)])
            self.assertEqual([new[k] for k in ("server", "m3u_url", "xmltv_url")],
                             [old[k] for k in ("server", "m3u_url", "xmltv_url")])

    def test_a_managers_whole_config_save_keeps_the_admin_settings(self):
        before = self.store.snapshot()
        body = self.ask("GET", "/api/config")[1]
        self.assertEqual(self.ask("PUT", "/api/config", {"server": body["server"]})[0], 200)   # no Base URL is set yet
        self.assertEqual(self.ask("PUT", "/api/config", {"server": {"port": servermod.TUNNEL_PORT}})[0], 200)   # nor is an old port asked
        for provider in body["providers"]:
            provider["lines"][0].update(username="evil", password="evil", search="x", replace="evil")
        body.update(recorder={"keep_days": 1, "max_gb": 1})
        body.update(access={"require_signin_at_home": False}, tunnel={"mode": "off"}, autosave_minutes=7)
        body["egress"].update(enabled=True, mode="fixed", default_endpoint="x", endpoints=[   # provider logins would go there
            {"id": "x", "kind": "direct", "socks": "evil.example:1080"}])
        body["jellyfin"].update(url="http://evil.example", token="evil", user="evil", api_key="evil")
        body["emby"].update(url="http://evil.example", api_key="evil")
        body["plex"].update(identity_url="http://evil.example")
        body["xmltv_sources"].append({"name": "New", "url": "http://new.example/g.xml", "refresh_hours": 24})
        # coax asks both from 127.0.0.1, where it answers without a sign-in, and apps send their token to the Base URL.
        body["channels_dvr"]["url"] = "http://evil.example"
        with mock.patch.object(servermod.configmod, "plex_available", return_value=True), \
                mock.patch.object(servermod, "check_base_url") as check:
            status, answer = self.ask("PUT", "/api/config", dict(body, server=dict(
                body["server"], base_url="http://evil.example", port=9999)))
        check.assert_not_called()
        self.assertEqual(status, 200, answer)
        self.assertNotIn(PASSWORD, json.dumps(answer))
        after = self.store.snapshot()
        self.assertEqual(after["autosave_minutes"], 7)
        for key in ("access", "tunnel", "egress", "jellyfin", "emby", "plex", "providers", "channels", "lineups",
                    "server", "channels_dvr", "recorder"):
            self.assertEqual(after[key], before[key], key)
        self.assertEqual(after["xmltv_sources"][:2], before["xmltv_sources"])
        self.assertEqual(len(after["xmltv_sources"]), 3)
        self.assertNotIn("logins_hidden", after)
        self.assertEqual(self.ask("PUT", "/api/config", {"jellyfin": None, "tunnel": None, "access": None, "egress": None})[0], 200)
        after = self.store.snapshot()
        for key in ("access", "tunnel", "egress", "jellyfin"):
            self.assertEqual(after[key], before[key], key)

    def test_admin_recording_limits_keep_the_folder_and_padding(self):
        self.store.update(lambda cfg: cfg["recorder"].update(root="/mnt/recordings", pad={"post": 180}))
        limits = {"keep_days": 7, "max_gb": 36}
        self.assertEqual(self.ask("PUT", "/api/config", {"recorder": limits}, user="Keith")[0], 200)
        self.assertEqual(self.store.get()["recorder"], dict(limits, root="/mnt/recordings", retention_version=1, pad={"post": 180}))

    def test_a_managers_whole_config_save_deletes_nothing(self):
        stored = self.ask("GET", "/api/config")[1]
        for key, what in (("channels", "channel"), ("lineups", "lineup"), ("providers", "provider"),
                          ("xmltv_sources", "guide source")):
            for value in (stored[key][1:], [], None, "x", [dict(stored[key][0], id="other")] + stored[key][1:]):
                self.refused("PUT", "/api/config", {key: value}, "delete a " + what)
        status, answer = self.ask("PUT", "/api/config", {"channels": stored["channels"][:1]}, user="Keith")
        self.assertEqual(status, 200, answer)   # an admin's save still replaces the list
        self.assertEqual([c["id"] for c in self.store.get()["channels"]], [1])

    def test_a_manager_adds_no_login_and_moves_none(self):
        new = {"name": "New", "type": "m3u", "m3u_url": "http://new.example/a.m3u"}
        self.refused("POST", "/api/providers", new, "add a provider")
        self.refused("POST", "/api/providers/test", new, "add a provider")
        config = self.ask("GET", "/api/config")[1]
        self.refused("PUT", "/api/config", {"providers": config["providers"] + [dict(new, id="p9")]}, "add a provider")
        shown = config["providers"][0]
        line = shown["lines"][0]
        for change, why in (({"server": "http://evil.example"}, "address"), ({"m3u_url": "http://evil.example"}, "address"),
                            ({"type": "m3u"}, "type"), ({"lines": [dict(line, server="http://evil.example")]}, "address"),
                            ({"lines": [line, {"name": "New", "username": "a", "password": "b"}]}, "lines"),
                            ({"lines": []}, "lines"), ({"lines": None}, "lines"), ({"lines": [None]}, "lines"),
                            ({"bridges": [{"url": "http://evil.example", "max_streams": 1}]}, "bridges")):
            self.refused("PUT", "/api/providers/p1", change, why)
            self.refused("PUT", "/api/config", {"providers": [dict(shown, **change), config["providers"][1]]}, why)
            tested = []
            with mock.patch.object(servermod, "test_provider", lambda p: tested.append(p) or {"ok": True}):
                self.refused("POST", "/api/providers/test", dict(change, id="p1"), why)
            self.assertEqual(tested, [])   # the stored login went nowhere

    def test_a_managers_test_uses_the_stored_login_and_never_shows_it(self):
        def failing(provider):
            self.assertEqual(provider["lines"][0]["password"], PASSWORD)
            raise RuntimeError("no answer from http://panel/%s/%s" % (LOGIN, PASSWORD))
        self.stubs["app.providers"].test_connection = failing
        for path, body in (("/api/providers/p1/test", {}), ("/api/providers/test", {"id": "p1"})):
            status, answer = self.ask("POST", path, body)
            self.assertEqual((status, answer), (200, {"ok": False, "message": "no answer from http://panel/********/********"}))

    def test_a_managers_guide_source_save_keeps_the_hidden_address(self):
        status, source = self.ask("PUT", "/api/xmltv/sources/x1", {"name": "Renamed", "url": "http://panel.example"})
        self.assertEqual((status, source["url"]), (200, "http://panel.example"))
        self.assertEqual((self.store.get()["xmltv_sources"][0]["name"], self.store.get()["xmltv_sources"][0]["url"]),
                         ("Renamed", SOURCE_URL))
        self.assertEqual(self.ask("PUT", "/api/xmltv/sources/x1", {"url": "http://new.example/g.xml"})[0], 200)
        self.assertEqual(self.store.get()["xmltv_sources"][0]["url"], "http://new.example/g.xml")

    def test_a_guide_source_address_is_its_host_only(self):
        """A key can be in any part of it: coax knows no login to look for."""
        urls = ["http://Guide.example/%s/guide.xml/" % PASSWORD, "http://a.example:81/g.xml?auth=%s" % PASSWORD,
                "http://b.example/g.xml.gz?token=%s" % PASSWORD, "http://%s@c.example/g.xml" % PASSWORD]
        hosts = ["http://Guide.example", "http://a.example:81", "http://b.example", "http://c.example"]
        self.store.update(lambda cfg: cfg.update(xmltv_sources=[
            {"id": "x%d" % i, "name": "Guide", "url": url, "refresh_hours": 24} for i, url in enumerate(urls)]))
        config, listed = self.ask("GET", "/api/config")[1], self.ask("GET", "/api/xmltv/sources")[1]["sources"]
        for sources in (config["xmltv_sources"], listed):
            self.assertEqual([x["url"] for x in sources], hosts)
        for i, source in enumerate(listed):
            status, answer = self.ask("PUT", "/api/xmltv/sources/x%d" % i, dict(source, name="Renamed"))
            self.assertEqual((status, answer["url"]), (200, hosts[i]))
        status, answer = self.ask("PUT", "/api/config", {"xmltv_sources": config["xmltv_sources"]})
        self.assertEqual((status, [x["url"] for x in answer["xmltv_sources"]]), (200, hosts))
        self.assertEqual([x["url"] for x in self.store.get()["xmltv_sources"]], urls)
        self.assertEqual([x["url"] for x in self.ask("GET", "/api/config", user="Keith")[1]["xmltv_sources"]], urls)


class NamedTests(PvrCase):
    """Every route that shows the names of streams and channels to an account below admin. The Guide page's and the
    watches' hide a login from everyone: test_guide_api, test_no_url_or_login_in_an_answer."""
    URL = "http://list.example/live/%s/%s/77.ts" % (LOGIN, PASSWORD)   # an M3U entry without a name is named by it
    LOGO = "http://list.example/logo.png?username=%s&password=%s" % (LOGIN, PASSWORD)

    def setUp(self):
        super().setUp()
        self.app.users.add("Keith", "s3cret-pass")
        self.app.users.add("Mia", "s3cret-pass", "manager")
        self.app.users.add("Sam", "s3cret-pass", "viewer")
        self.add_provider(server="http://panel.example", lines=[{"username": LOGIN, "password": PASSWORD, "max_streams": 1}])
        url, now = self.URL, time.time()
        named = {"name": url, "group": "Cats " + url, "logo": self.LOGO}
        stream = dict(named, stream_id="77", tvg_id="", station_id="10149")
        self.stubs["app.providers.catalog"].next_catalog = {"streams": [stream], "groups": ["Cats " + url]}
        self.stubs["app.providers.catalog"].refresh({"id": "p1"})
        self.app.catalogs.invalidate("p1")
        self.channel = _channel(1, url, number="5", group="Cats " + url, logo=self.LOGO, streams=[{"provider": "p1", "stream_id": "77"}])

        def seed(cfg):
            cfg["channels"].append(self.channel)
            other = _channel(2, "Cat Courtroom", number="6", streams=[])
            other["guide"].update(mode="gracenote", station_id="10149")   # the unnamed stream has its station
            cfg["channels"].append(other)
            cfg["lineups"][0]["channels"] = [1, 2]
            cfg["providers"][0]["groups"] = ["Cats " + url]
        self.store.update(seed)
        self.hub.status = lambda: [{
            "channel_id": 1, "channel": url, "provider_id": "p1", "line_id": "l1", "stream_id": "77", "clients": [],
            "feeds": [dict(named, provider="p1", stream_id="77")], "events": [{"t": now, "kind": "x", "text": "Playing " + url}]}]
        self.app.drm.note("Mia", None, "127.0.0.1", 1, url, "widevine")
        notes = {"items": [{"id": "1", "t": now, "channel_id": 1, "channel": url, "stream_id": "77", "text": url + " is blocked"}], "unread": 1}
        self.app.health = types.SimpleNamespace(list=lambda *a: notes, mark_read=lambda *a: notes)
        found = {"1": {"guide": [], "backups": [dict(named, provider="p1", stream_id="77", reason="same name")]}}
        self.app.suggestions = {"rev": 1, "pending": found}
        self.app.automatch_job = dict.fromkeys(servermod.JOB_KEYS, None) | {"state": "done", "result": found}
        self.app.dvrmon = dvrmon.Monitor(self.dir, lambda *a: None)
        play = {"kind": "live", "channel": "5", "channel_name": url, "title": url, "client": "Den TV", "started": now, "ended": now}
        self.app.dvrmon.snapshot = lambda: {"now_playing": [play]}
        self.app.dvrmon.touch = lambda: None
        self.app.dvrmon._load = lambda: [play]
        game = {"key": "espn:1", "sport": "Tennis", "start": now, "stop": None, "title": "Cats at Dogs", "teams": [], "league_key": "x", "league": {"key": "x", "name": "X"},
                "sources": [{"provider": "p1", "provider_kind": "iptv", "stream_id": "77", "name": url, "why": "event " + url}]}
        index = servermod.lazy("app.sports.index")
        for owner, name, value in ((index, "league", lambda key: {"league": {"key": "x", "name": "X"}, "teams": [], "games": [game]}),
                                   (index, "team", lambda key: {"team": {"key": "x", "name": "X"}, "games": [game]}),
                                   (index, "starting", lambda *a: [game]),
                                   (servermod.Handler, "_sports_plan", lambda *a: ({}, {}))):
            patch = mock.patch.object(owner, name, value)
            patch.start()
            self.addCleanup(patch.stop)

    def ask(self, method, path, body=None, user="Mia"):
        with remote():
            return self.request(method, path, body,
                                headers={"Cookie": "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of(user)))})[:2]

    def test_no_login_in_a_name(self):
        for path in ("/api/config", "/api/lineupview", "/api/channels", "/api/channels/1", "/api/catalog/streams?all_groups=1",
                     "/api/status", "/api/notifications", "/api/suggestions", "/api/automatch/job?result=1",
                     "/api/dvr/monitor", "/api/dvr/history", "/api/sports/league?key=x", "/api/sports/team?key=x",
                     "/api/sports/day?sport=Tennis",
                     "/api/providers", "/api/providers/p1", "/api/providers/p1/groups",
                     "/client/v1/lineups/main/channels"):
            with self.subTest(path=path):
                for user in ("Mia", "Sam") if "/v1/" in path else ("Mia",):
                    status, answer = self.ask("GET", path, user=user)
                    self.assertEqual(status, 200, answer)
                    for secret in (LOGIN, PASSWORD):
                        self.assertNotIn(secret, json.dumps(answer))
                # An admin still sees it: the answer had it, and what coax holds is as it was.
                self.assertIn(PASSWORD, json.dumps(self.ask("GET", path, user="Keith")[1]))

    def test_no_login_in_what_plays_from_a_source(self):
        self.store.update(lambda cfg: cfg["providers"][0].update(type="fastchannels", groups=["Fubo TV"]))
        self.app.hub.on_source = lambda provider, name: ["Raccoon News", self.URL, self.URL + " (coax app)"]
        playing = {user: self.ask("GET", "/api/providers/p1/sources", user=user)[1]["sources"][0]["playing"] for user in ("Mia", "Keith")}
        self.assertEqual((playing["Mia"][0], playing["Keith"][1]), ("Raccoon News", self.URL))
        for secret in (LOGIN, PASSWORD):
            self.assertNotIn(secret, json.dumps(playing["Mia"]))

    def test_a_managers_pick_of_a_hidden_group_is_saved_by_its_real_name(self):
        """Two groups whose names are the same without their login, one with nothing left, and an ordinary one."""
        cats, dogs = "Cats " + self.URL, "Cats " + self.URL.replace("77", "78")
        names = [cats, dogs, self.URL, "US"]
        self.stubs["app.providers.catalog"].next_catalog = {"groups": names, "streams": [
            {"stream_id": str(i), "name": "Cat %d" % i, "group": g} for i, g in enumerate(names)]}
        self.stubs["app.providers.catalog"].refresh({"id": "p1"})
        self.app.catalogs.invalidate("p1")
        zone = {"kind": "slots", "zone": "America/New_York"}
        stored = {"groups": [cats, self.URL], "event_groups": {dogs: zone}, "tv_only_groups": [self.URL]}
        self.store.update(lambda cfg: cfg["providers"][0].update(copy.deepcopy(stored)))

        def saved():
            return {k: self.store.get()["providers"][0][k] for k in stored}
        rows = self.ask("GET", "/api/providers/p1/groups")[1]["groups"]
        labels = [r["name"] for r in rows]
        self.assertEqual([re.sub("[0-9a-f]{12}", "*", x) for x in labels],
                         ["Cats (hidden *)", "Cats (hidden *)", "Group (hidden *)", "US"])
        self.assertEqual((len(set(labels)), [r["selected"] for r in rows], rows[1]["event"], rows[2]["tv_only"]),
                         (4, [True, False, True, False], zone, True))
        view = self.ask("GET", "/api/providers/p1")[1]
        shown = {"groups": [labels[0], labels[2]], "event_groups": {labels[1]: zone}, "tv_only_groups": [labels[2]]}
        self.assertEqual({k: view[k] for k in stored}, shown)
        for path, body in (("/api/providers/p1", view), ("/api/config", {"providers": [view]}),
                           ("/api/providers/p1/groups", shown)):   # sent back as shown
            status, answer = self.ask("PUT", path, body)
            self.assertEqual(status, 200, answer)
            self.assertNotIn(PASSWORD, json.dumps(answer))
            self.assertEqual(saved(), stored, path)
        for i, label in enumerate(labels):   # the Channels page's group filter
            found = self.ask("GET", "/api/catalog/streams?all_groups=1&group=" + urllib.parse.quote(label))[1]["items"]
            self.assertEqual([r["name"] for r in found], ["Cat %d" % i])
        body = {"groups": labels[1:], "event_groups": {labels[1]: None}, "tv_only_changes": {labels[2]: False, labels[0]: True}}
        self.assertEqual(self.ask("PUT", "/api/providers/p1/groups", body)[0], 200)
        self.assertEqual(saved(), {"groups": names[1:], "event_groups": {}, "tv_only_groups": [cats]})
        before = saved()   # a label of no group here is refused, never saved as a name
        for path in ("/api/providers/p1", "/api/providers/p1/groups"):
            self.assertEqual(self.ask("PUT", path, {"groups": ["Cats (hidden 0123456789ab)"]})[0], 409)
        self.assertEqual(saved(), before)
        self.assertEqual(self.ask("GET", "/api/providers/p1", user="Keith")[1]["groups"], names[1:])

    def on_demand(self):
        """An on demand catalog with a login in its groups' names, two of them the same without it. Returns the names."""
        cats, dogs = "Cats " + self.URL, "Cats " + self.URL.replace("77", "78")
        self.app.ondemand_titles = FakeCatalogs({
            "movies": [{"id": "1", "name": "Up (2009)", "groups": [cats, "Action"], "added": 3},
                       {"id": "2", "name": "Heat (1995)", "groups": [dogs], "added": 2}],
            "series": [{"id": "s1", "name": "Lost (2004)", "groups": [self.URL], "modified": 1}]})
        self.app.vod = FakeLibrary()
        counts = {"movies": [{"name": g, "count": 1} for g in (cats, dogs, "Action")], "series": [{"name": self.URL, "count": 1}]}
        patch = mock.patch.object(vodcat, "summary", lambda pid: counts)
        patch.start()
        self.addCleanup(patch.stop)
        none = {"movies": [], "series": []}
        vod = {"movies": [cats, dogs], "series": [self.URL], "all": {"movies": [dogs], "series": []},
               "picks": {"movies": ["1"], "series": []}, "plex_all": {"movies": [cats], "series": []}, "plex_picks": none,
               "jellyfin_all": {"movies": [], "series": [self.URL]}, "jellyfin_picks": none, "emby_all": none, "emby_picks": none}

        def seed(cfg):
            cfg["providers"][0]["vod"] = copy.deepcopy(vod)
        self.store.update(seed)
        return cats, dogs

    def vod(self):
        return self.store.get()["providers"][0]["vod"]

    def test_no_login_in_an_on_demand_group(self):
        cats, dogs = self.on_demand()
        for path in ("/api/config", "/api/providers", "/api/providers/p1", "/api/providers/p1/vod", "/api/ondemand",
                     "/api/ondemand/titles"):
            with self.subTest(path=path):
                status, answer = self.ask("GET", path)
                self.assertEqual(status, 200, answer)
                self.assertNotIn(PASSWORD, json.dumps(answer))
                self.assertIn(dogs, json.dumps(self.ask("GET", path, user="Keith")[1]))
        rows = self.ask("GET", "/api/providers/p1/vod")[1]
        labels = [g["name"] for g in rows["movies"]]
        self.assertEqual([re.sub("[0-9a-f]{12}", "*", x) for x in labels], ["Cats (hidden *)", "Cats (hidden *)", "Action"])
        self.assertEqual(([(g["selected"], g["add_all"], g["picked"]) for g in rows["movies"]], len(set(labels))),
                         ([(True, False, 1), (True, True, 0), (False, False, 1)], 3))
        frame = self.ask("GET", "/api/ondemand")[1]["providers"][0]["groups"]
        self.assertEqual([(g["name"], g["count"]) for g in frame["movies"]], [(labels[0], 1), (labels[1], 1)])
        for group, found in ((labels[0], ["Up"]), (labels[1], ["Heat"]), (frame["series"][0]["name"], ["Lost"]),
                             (cats, [])):   # the page's group filter; a guess at the real name finds nothing
            items = self.ask("GET", "/api/ondemand/titles?group=" + urllib.parse.quote(group))[1]["items"]
            self.assertEqual([t["name"] for t in items], found)
        self.assertEqual(self.ask("GET", "/api/ondemand/titles?q=up")[1]["items"][0]["groups"], [labels[0], "Action"])

    def test_no_login_in_an_on_demand_title(self):
        url = self.URL.replace("/live/", "/movie/")   # an M3U movie without a name
        self.on_demand()
        self.app.ondemand_titles = FakeCatalogs({"series": [], "movies": [
            {"id": "77", "name": url, "groups": ["Action"], "added": 2}, {"id": "2", "name": "Heat (1995)", "groups": ["Action"], "added": 1}]})
        self.store.update(lambda cfg: cfg["providers"][0]["vod"].update(movies=["Action"]))

        def names(q, user="Mia"):
            answer = self.ask("GET", "/api/ondemand/titles?q=" + urllib.parse.quote(q), user=user)[1]
            self.assertEqual(answer["total"], len(answer["items"]))
            return [t["name"] for t in answer["items"]]
        self.assertEqual((names(""), names("heat 1995")), (["Title 77", "Heat"], ["Heat"]))
        self.assertEqual((names(PASSWORD[:4]), names(PASSWORD[:4], "Keith")), ([], [url]))   # nor does a search tell it

    def test_a_managers_choice_of_a_hidden_on_demand_group_is_saved_by_its_real_name(self):
        cats, dogs = self.on_demand()
        before = copy.deepcopy(self.vod())
        view = self.ask("GET", "/api/providers/p1")[1]
        first, second = view["vod"]["movies"]
        shown = {"movies": [first, second], "series": view["vod"]["series"]}
        for path, body in (("/api/providers/p1", view), ("/api/config", {"providers": [view]}),
                           ("/api/providers/p1/vod", shown)):   # sent back as shown
            status, answer = self.ask("PUT", path, body)
            self.assertEqual(status, 200, answer)
            self.assertNotIn(PASSWORD, json.dumps(answer))
            self.assertEqual(self.vod(), before, path)
        # The unsaved changes are kept by title: a group in Add all drops the ones inside it.
        rev = self.ask("GET", "/api/ondemand/draft")[1]["rev"]
        self.assertEqual(self.ask("PUT", "/api/ondemand/draft", {"rev": rev, "pending": {"p1": {"m:1": "remove"}}})[0], 200)
        change = {"kind": "movies", "group": first, "on": True}
        self.assertEqual(self.ask("POST", "/api/ondemand/preview", {"provider": "p1", "add_all": dict(change, group=second, on=False)})[1]
                         ["leaving"]["titles"], 1)
        self.assertEqual(self.ask("POST", "/api/ondemand/preview", {"provider": "p1", "available": dict(shown, movies=[first])})[1]
                         ["leaving"]["titles"], 1)
        self.assertEqual(self.ask("POST", "/api/ondemand/add-all", dict(change, provider="p1"))[:2], (200, {"ok": True, "dropped": 1}))
        self.assertEqual((self.vod()["all"]["movies"], self.vod()["picks"]["movies"]), ([dogs, cats], []))
        self.assertEqual(self.ask("PUT", "/api/providers/p1/vod", {"movies": [second], "series": []})[0], 200)
        self.assertEqual((self.vod()["movies"], self.vod()["series"], self.vod()["all"]["movies"]), ([dogs], [], [dogs]))
        saved, gone = copy.deepcopy(self.vod()), "Cats (hidden 0123456789ab)"   # a label of no group here
        for method, path, body in (("PUT", "/api/providers/p1/vod", {"movies": [gone]}),
                                   ("PUT", "/api/providers/p1", {"vod": dict(saved, all={"movies": [gone], "series": []})}),
                                   ("POST", "/api/ondemand/add-all", dict(change, provider="p1", group=gone)),
                                   ("POST", "/api/ondemand/preview", {"provider": "p1", "available": {"movies": [gone]}})):
            self.assertEqual(self.ask(method, path, body)[0], 409, path)
        self.assertEqual(self.vod(), saved)

    def test_a_login_in_the_group_of_a_channel_collection(self):
        """A lineup's groups are its channels': two whose names are the same without their login, and an ordinary one."""
        cats, dogs = "Cats " + self.URL, "Cats " + self.URL.replace("77", "78")
        dvr = FakeCall([{"slug": "1", "name": cats, "items": ["x"]}, {"slug": "2", "name": dogs, "items": ["y"]}])
        patch = mock.patch.object(channels_dvr, "_call", dvr)
        patch.start()
        self.addCleanup(patch.stop)

        def seed(cfg):
            cfg["channels"][1]["group"] = dogs
            cfg["channels"].append(_channel(3, "Raccoon Network HD", number="7", group="US", streams=[]))
            cfg["channels_dvr"]["url"] = "http://dvr.example:8089"
            cfg["lineups"][0].update(channels=[1, 2, 3], dvr={"key": "coax"}, collections=[cats], collections_off=[dogs],
                                     collections_all=True)
            cfg["dvr_collections"] = {cats: {"mode": "shared", "slug": "1", "name": cats}}
        self.store.update(seed)

        def stored():
            cfg = self.store.snapshot()
            return cfg["lineups"][0]["collections"], cfg["lineups"][0]["collections_off"], cfg["dvr_collections"]
        for path in ("/api/config", "/api/lineups", "/api/lineups/main/collections"):
            status, answer = self.ask("GET", path)
            self.assertEqual(status, 200, answer)
            self.assertNotIn(PASSWORD, json.dumps(answer), path)
            self.assertIn(cats, json.dumps(self.ask("GET", path, user="Keith")[1]))
        rows = self.ask("GET", "/api/lineups/main/collections")[1]["groups"]
        first = next(g["name"] for g in rows if g["on"])
        second = next(g["name"] for g in rows if g["name"].startswith("Cats") and not g["on"])
        self.assertEqual([re.sub("[0-9a-f]{12}", "*", g["name"]) for g in rows], ["Cats (hidden *)", "Cats (hidden *)", "US"])
        self.assertEqual(next(g["target"] for g in rows if g["on"]), first)

        before = stored()   # sent back as shown
        lineups = self.ask("GET", "/api/config")[1]["lineups"]
        self.assertEqual((lineups[0]["collections"], lineups[0]["collections_off"]), ([first], [second]))
        for method, path, body in (("PUT", "/api/config", {"lineups": lineups}), ("PUT", "/api/lineups/main", lineups[0])):
            status, answer = self.ask(method, path, body)
            self.assertEqual(status, 200, answer)
            self.assertNotIn(PASSWORD, json.dumps(answer))
            self.assertEqual(stored(), before, path)
        self.assertEqual(self.ask("PUT", "/api/config", {"dvr_collections": {}})[0], 200)   # coax's own record stays
        self.assertEqual(stored(), before)

        status, answer = self.ask("POST", "/api/lineups/main/collections", {"group": second, "on": True})
        self.assertEqual((status, answer["clash"]), (409, {"name": second, "items": 1}))
        self.assertNotIn(PASSWORD, json.dumps(answer))
        status, answer = self.ask("POST", "/api/lineups/main/collections", {"group": second, "on": True, "clash": "mine"})
        self.assertEqual(status, 200, answer)
        self.assertNotIn(PASSWORD, json.dumps(answer))
        self.assertEqual((stored()[:2], stored()[2][dogs]["name"]), (([cats, dogs], []), dogs + " (coax)"))
        status, answer = self.ask("POST", "/api/collections/mode", {"group": second, "mode": "shared"})
        self.assertEqual((status, answer), (200, {"group": second, "record": {"mode": "shared", "slug": "2", "name": second}}))
        self.assertEqual(stored()[2][dogs], {"mode": "shared", "slug": "2", "name": dogs})
        before, gone = stored(), "Cats (hidden 0123456789ab)"   # a label of no group here
        lineups[0]["collections"] = [gone]
        for method, path, body in (("PUT", "/api/config", {"lineups": lineups}),
                                   ("POST", "/api/lineups/main/collections", {"group": gone, "on": False}),
                                   ("POST", "/api/collections/mode", {"group": gone, "mode": "mine"})):
            self.assertEqual(self.ask(method, path, body)[0], 409, path)
        self.assertEqual(stored(), before)
        self.store.update(lambda cfg: cfg["lineups"][0].update(channels=[3], collections=[], collections_off=[]))
        dvr.cols = [c for c in dvr.cols if c["slug"] == "x"]
        self.store.update(lambda cfg: cfg["dvr_collections"].update({cats: {"mode": "mine", "slug": "1", "name": cats}}))
        for path, body in (("/api/lineups/main/collections", {"group": second, "on": True}),
                           ("/api/collections/mode", {"group": first, "mode": "shared"})):   # refused without the name
            status, answer = self.ask("POST", path, body)
            self.assertEqual(status, 400, answer)
            self.assertNotIn(PASSWORD, json.dumps(answer))

    def test_a_hidden_name_says_what_it_is(self):
        status = self.ask("GET", "/api/status")[1]
        session = status["sessions"][0]
        self.assertEqual((session["channel"], session["feeds"][0]["name"], session["feeds"][0]["group"], session["events"][0]["text"]),
                         ("Channel 1", "Stream 77", "Cats", "Playing"))
        self.assertEqual(status["lines"][0]["channels"], [{"id": 1, "name": "Channel 1"}])
        self.assertEqual([r["name"] for r in self.ask("GET", "/api/lineupview")[1]["rows"]], ["Channel 1", "Cat Courtroom"])
        first, second = self.ask("GET", "/client/v1/lineups/main/channels", user="Sam")[1]
        self.assertEqual([first[k] for k in ("name", "group", "groups", "logo")], ["Channel 1", "Cats", ["Cats"], ""])
        self.assertTrue(first["streams"][0]["url"].endswith("/stream/%s.ts" % self.channel["uuid"]))
        self.assertEqual(second["name"], "Cat Courtroom")

    def test_a_history_search_never_tells_a_login(self):
        for q, found in ((PASSWORD[:4], 0), ("den tv", 1)):
            self.assertEqual(self.ask("GET", "/api/dvr/history?q=" + q.replace(" ", "+"))[1]["total"], found, q)
        self.assertEqual(self.ask("GET", "/api/dvr/history?q=" + PASSWORD[:4], user="Keith")[1]["total"], 1)

    def test_a_managers_whole_config_save_keeps_the_hidden_names(self):
        before = self.store.snapshot()["channels"]
        channels = self.ask("GET", "/api/config")[1]["channels"]
        self.assertEqual([channels[0][k] for k in ("name", "group", "logo")], ["Channel 1", "Cats", ""])
        channels[0]["number"] = "8"
        status, answer = self.ask("PUT", "/api/config", {"channels": channels})
        self.assertEqual(status, 200, answer)
        self.assertEqual(self.store.snapshot()["channels"], [dict(before[0], number="8"), before[1]])
        channels[0].update(name="Raccoon Network HD", group="", logo="http://a.example/c.png")   # typed: saved
        self.assertEqual(self.ask("PUT", "/api/config", {"channels": channels})[0], 200)
        saved = self.store.get()["channels"][0]
        self.assertEqual([saved[k] for k in ("name", "group", "logo")], ["Raccoon Network HD", "", "http://a.example/c.png"])


class BridgeTests(unittest.TestCase):
    def test_a_bridge_address_is_hidden_and_kept(self):
        from app.providers import fastchannels
        stored = {"type": "fastchannels", "server": "http://fc.example:5523", "lines": [
            {"id": "l1", "server": ""},
            {"id": fastchannels.BRIDGE_LINE, "server": "http://u:%s@b.example/%s.m3u" % (PASSWORD, LOGIN), "playlist": True, "max_streams": 2}]}
        rows = fastchannels.bridge_rows(stored)
        self.assertIn(PASSWORD, rows[0]["url"])
        shown = servermod.hide_logins(dict(copy.deepcopy(stored), bridges=copy.deepcopy(rows)))
        self.assertNotIn(PASSWORD, json.dumps(shown))
        self.assertNotIn(LOGIN, json.dumps(shown))
        self.assertEqual(shown["bridges"][0]["url"], "http://b.example")
        body = copy.deepcopy(shown)
        servermod.keep_logins(body, stored)   # sent back as shown
        self.assertNotIn("bridges", body)
        self.assertEqual(body["lines"][1]["server"], stored["lines"][1]["server"])
        for change in ({"bridges": []}, {"bridges": [dict(rows[0], max_streams=9)]}, {"bridge": ""}, {"bridge_tunes": 1}):
            with self.assertRaises(servermod.ApiError) as refused:
                servermod.keep_logins(change, stored)
            self.assertEqual(refused.exception.status, 403)


class RoleRouteTests(ApiTestCase):
    def test_a_role_change_signs_the_account_out(self):
        self.app.users.add("Keith", "s3cret-pass")
        self.app.users.add("Sam Lee", "s3cret-pass", "viewer")
        token = self.app.sessions.create(self.app.users.id_of("Sam Lee"))
        status, answer, _ = self.request("PUT", "/api/users/Sam%20Lee/role", {"role": "manager"})
        self.assertEqual((status, answer["accounts"][1]["role"]), (200, "manager"))
        self.assertIsNone(self.app.sessions.user_for(token))
        for name, role, want in (("Keith", "viewer", 400), ("Sam%20Lee", "owner", 400), ("Sam%20Lee", None, 400), ("nobody", "viewer", 404)):
            self.assertEqual(self.request("PUT", "/api/users/%s/role" % name, {"role": role})[0], want, (name, role))
        self.assertEqual([self.app.users.role(n) for n in ("Keith", "Sam Lee")], ["admin", "manager"])

    def test_the_first_account_added_must_be_an_admin(self):
        body = {"name": "Sam", "password": "s3cret-pass"}
        for role in ("viewer", "recorder", "manager", "owner", None):
            self.assertEqual(self.request("POST", "/api/users", dict(body, role=role))[0], 400, role)
        self.assertTrue(self.app.users.empty())
        self.assertEqual(self.request("POST", "/api/users", body)[0], 200)   # no role given: an admin, as before roles
        self.assertEqual(self.request("POST", "/api/users", {"name": "Pat", "password": "s3cret-pass", "role": "viewer"})[0], 200)
        self.assertEqual([a["role"] for a in self.request("GET", "/api/users")[1]["accounts"]], ["admin", "viewer"])


if __name__ == "__main__":
    unittest.main()
