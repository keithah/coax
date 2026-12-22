import http.client
import json
import os
import re
import shutil
import tempfile
import unittest
from unittest import mock

from app import auth
from app import server as servermod
from tests.test_auth_server import remote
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
        with self.assertRaises(ValueError):     # the only account too
            self.users.delete("Sam")

    def test_detail_never_has_a_hash(self):
        self.users.add("Keith", "s3cret-pass")
        self.users.add("Sam", "other-pass", "viewer")
        self.users.new_app_password("Sam")
        self.assertEqual(self.users.detail(), [{"name": "Keith", "role": "admin", "app": False, "pin": False},
                                               {"name": "Sam", "role": "viewer", "app": True, "pin": False}])


# The spec's role table (docs/superpowers/specs/2026-12-22-coax-clients-design.md, Roles): the least role, then requests.
# Recordings have no routes yet, so nothing needs a recorder.
MATRIX = {
    "viewer": [
        "GET /api/guide", "GET /api/guide/grid", "GET /api/guide/watch", "GET /api/watch", "GET /api/watch.m3u",
        "GET /api/watch/abcdefgh", "POST /api/watch/abcdefgh/stop", "GET /api/version", "GET /api/languages",
        "GET /stream/abc.ts", "GET /output/m3u/main.m3u", "GET /pvr/v1/lineups", "GET /hdhr/main/lineup.json",
        "GET /livetv/main.m3u", "GET /vod/p1/m/7.mkv"],
    "manager": [
        "GET /api/status", "GET /api/log", "POST /api/status/stop", "POST /api/channels/1/switch",
        "POST /api/channels/1/feed", "POST /api/channels/1/unblock", "POST /api/dvr/monitor/stop",
        "GET /api/config", "PUT /api/config", "GET /api/providers", "PUT /api/providers/p1", "POST /api/channels",
        "PUT /api/channels/1", "POST /api/lineups", "PUT /api/lineups/main", "POST /api/guide/add", "GET /api/sports",
        "POST /api/sports/guide", "POST /api/sports/record", "PUT /api/suggestions", "POST /api/automatch/start",
        "POST /api/notifications/clear", "POST /api/egress/test", "POST /api/lineups/main/dvr",
        "POST /api/lineups/main/jellyfin", "GET /api/backups", "POST /api/backups"],
    "admin": [
        "DELETE /api/channels/1", "POST /api/channels/bulk-delete", "DELETE /api/lineups/main",
        "DELETE /api/providers/p1", "DELETE /api/xmltv/sources/x1", "DELETE /api/backups/config-1.json",
        "POST /api/backups/config-1.json/restore",
        "GET /api/backups/config-1.json",       # the whole config, provider logins included
        "GET /api/users", "POST /api/users", "PUT /api/users/Sam", "DELETE /api/users/Sam",
        "POST /api/users/Sam/app-password", "DELETE /api/users/Sam/app-password", "GET /api/audit",
        "GET /api/log/download", "GET /api/tunnel", "PUT /api/tunnel", "POST /api/tunnel/test",
        "POST /api/tunnel/connect", "POST /api/dvr/maintenance/scan", "POST /api/dvr/clients/remove",
        "POST /api/dvr/jobs/cancel", "POST /api/dvr/backups/create", "POST /api/dvr/backups/delete",
        "POST /api/dvr/backups/restore", "GET /api/dvr/backups/download", "POST /api/plex/connect",
        "GET /api/plex/connect/abc", "POST /api/plex/disconnect", "POST /api/jellyfin/connect",
        "GET /api/jellyfin/connect/abc", "POST /api/jellyfin/disconnect", "POST /api/jellyfin/remove",
        "POST /api/emby/remove", "POST /api/lineups/main/jellyfin/remove", "POST /api/lineups/main/emby/remove"],
}
MACHINE = ("/stream/", "/output/", "/hdhr/", "/livetv/", "/vod/", "/pvr/v1/", "/internal/")


class RouteRoleTests(ApiTestCase):
    def ask(self, line, user=None):
        """(status, answer) of "METHOD /path", signed in as user."""
        method, path = line.split()
        headers = {"Cookie": "%s=%s" % (auth.COOKIE, self.app.sessions.create(user))} if user else {}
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
                if method == "DELETE":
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
                         headers={"Cookie": "%s=%s" % (auth.COOKIE, self.app.sessions.create("viewer"))})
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


if __name__ == "__main__":
    unittest.main()
