"""Device tokens: the store, and what a request with one may do."""
import json
import os
import shutil
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock

from app import audit
from app import auth
from app import server as servermod
from tests.test_auth_server import remote
from tests.test_server_api import ApiTestCase


class DeviceStoreTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)
        self.path = os.path.join(self.dir, "devices.json")
        self.devices = auth.Devices(self.dir)

    def test_create_and_lookup_across_a_restart(self):
        device_id, token = self.devices.create("Sam", " Den TV ", "tv", "viewer")
        want = {"id": device_id, "user": "Sam", "name": "Den TV", "kind": "tv", "cap": "viewer",
                "linked_by": "Sam", "pin": None, "top": None, "profile": None}
        for devices in (self.devices, auth.Devices(self.dir)):
            self.assertEqual(devices.lookup(token), want)
            for wrong in ("", "x", device_id, token[:-1], auth.Sessions._key(token)):
                self.assertIsNone(devices.lookup(wrong))
        with open(self.path) as handle:
            self.assertNotIn(token, handle.read())
        self.assertEqual(stat.S_IMODE(os.stat(self.path).st_mode), 0o600)

    def test_remote_viewer_restriction_survives_restart_and_stays_private(self):
        _, token = self.devices.create("Sam", "Den TV", "tv", "viewer", viewer_only=True)
        for devices in (self.devices, auth.Devices(self.dir)):
            self.assertIs(devices.lookup(token)["viewer_only"], True)
            self.assertNotIn("viewer_only", devices.list()[0])

    def test_a_user_past_the_most_devices_loses_the_one_used_longest_ago(self):
        _, other = self.devices.create("Keith", "Phone", "app", "admin")
        with mock.patch.object(auth, "DEVICE_MAX", 3), mock.patch.object(auth.time, "time", side_effect=range(100, 200)):
            tokens = [self.devices.create("Sam", "Phone %d" % i, "app", "viewer")[1] for i in range(4)]
            self.assertIsNone(self.devices.lookup(tokens[0]))
            self.assertEqual([self.devices.lookup(t)["name"] for t in tokens[1:]], ["Phone 1", "Phone 2", "Phone 3"])
        self.assertIsNotNone(self.devices.lookup(other))

    def test_a_list_has_no_token_or_hash(self):
        _, token = self.devices.create("Sam", "Den TV", "tv", "viewer")
        self.devices.create("Keith", "Phone", "app", "admin")
        self.assertEqual([d["name"] for d in self.devices.list()], ["Den TV", "Phone"])
        mine = self.devices.list("SAM")
        self.assertEqual([set(d) for d in mine], [{"id", "user", "name", "kind", "cap", "profile", "created", "used"}])
        self.assertNotIn(auth.Sessions._key(token), json.dumps(mine))

    def test_bad_values_are_refused(self):
        for args in (("", "tv", "viewer"), ("x" * 65, "tv", "viewer"), (None, "tv", "viewer"),
                     ("TV", "fridge", "viewer"), ("TV", "tv", "owner"), ("TV", "tv", None)):
            with self.assertRaises(ValueError):
                self.devices.create("Sam", *args)
        self.assertEqual(self.devices.list(), [])

    def test_change_and_end(self):
        one, t1 = self.devices.create("Sam", "One", "tv", "viewer")
        two, t2 = self.devices.create("Sam", "Two", "tv", "viewer")
        _, t3 = self.devices.create("Keith", "Three", "app", "admin")
        self.assertTrue(self.devices.rename(one, "Uno"))
        self.assertTrue(self.devices._set(one, user="Keith"))
        with self.assertRaises(ValueError):
            self.devices.rename(one, " ")
        for missing in (self.devices.rename("nope", "x"), self.devices.set_profile("nope", "p"), self.devices.revoke("nope")):
            self.assertFalse(missing)
        self.devices = auth.Devices(self.dir)
        self.assertEqual((self.devices.lookup(t1)["name"], self.devices.lookup(t1)["user"]), ("Uno", "Keith"))
        self.assertTrue(self.devices.revoke(two))
        self.devices.end_user("KEITH")
        for devices in (self.devices, auth.Devices(self.dir)):
            self.assertEqual([devices.lookup(t) for t in (t1, t2, t3)], [None] * 3)

    def test_explicit_role_changes_only_raise_marked_home_devices_after_restart(self):
        _, older = self.devices.create("Sam", "Old", "home", "viewer")
        _, linked = self.devices.create("Sam", "Linked", "tv", "viewer", linked_by="Sam")
        _, direct = self.devices.create("Sam", "Direct", "tv", "viewer", home=True)
        auth.Devices(self.dir).set_home_role("Sam", "admin")
        again = auth.Devices(self.dir)
        self.assertEqual([again.lookup(t)["cap"] for t in (older, linked, direct)], ["viewer", "viewer", "admin"])

    def test_a_failed_replacement_keeps_the_existing_device(self):
        _, token = self.devices.create("Sam", "Den TV", "tv", "viewer")
        with mock.patch.object(auth, "DEVICE_MAX", 1), mock.patch.object(auth, "_save", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                self.devices.create("Sam", "New TV", "tv", "viewer")
        self.assertIsNotNone(self.devices.lookup(token))
        self.assertEqual([d["name"] for d in self.devices.list()], ["Den TV"])

    def test_a_removal_that_could_not_be_saved_can_be_tried_again(self):
        for remove in (lambda: self.devices.revoke(device_id), lambda: self.devices.end_user("Sam")):
            device_id, token = self.devices.create("Sam", "Den TV", "tv", "viewer")
            with mock.patch.object(auth, "_save", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    remove()
            self.assertIsNotNone(self.devices.lookup(token))   # still listed, so it can be ended again
            remove()
            self.assertIsNone(self.devices.lookup(token))
            self.assertIsNone(auth.Devices(self.dir).lookup(token))

    def test_the_account_that_linked_a_device_takes_it_along(self):
        _, moved = self.devices.create("Sam", "One", "tv", "admin")
        _, old = self.devices.create("Sam", "Two", "tv", "admin")   # stored before coax kept who linked a device
        for item in self.devices.items.values():
            item["user"] = "Keith"
            if item["name"] == "Two":
                item.pop("linked_by", None)
        self.devices.end_user("none")
        self.assertTrue(self.devices.lookup(moved))
        self.devices.end_user("SAM")
        for devices in (self.devices, auth.Devices(self.dir)):
            self.assertEqual([bool(devices.lookup(t)) for t in (moved, old)], [False, True])

    def test_used_is_touched_once_a_minute_and_old_devices_dropped_at_load(self):
        _, token = self.devices.create("Sam", "Den TV", "tv", "viewer")

        def used(ago):
            with open(self.path) as handle:
                data = json.load(handle)
            next(iter(data.values()))["used"] = time.time() - ago
            with open(self.path, "w") as handle:
                json.dump(data, handle)
            before = os.stat(self.path).st_ino   # a save replaces the file
            devices = auth.Devices(self.dir)
            return bool(devices.lookup(token)), os.stat(self.path).st_ino != before
        self.assertEqual(used(30), (True, False))
        self.assertEqual(used(90), (True, True))
        self.assertEqual(used(179 * 86400), (True, True))
        self.assertEqual(used(181 * 86400), (False, False))

    def test_a_device_unused_for_180_days_ends_while_coax_runs(self):
        _, token = self.devices.create("Sam", "Den TV", "tv", "viewer")
        item = next(iter(self.devices.items.values()))
        item["used"] = time.time() - 181 * 86400
        self.assertIsNone(self.devices.lookup(token))
        self.assertIsNone(self.devices.lookup(token))   # and asking does not count as a use
        item["used"] = time.time() - 179 * 86400
        self.assertTrue(self.devices.lookup(token))

    def test_a_damaged_file_is_no_devices(self):
        for text in ("{", "[]", '{"a": 1, "b": {"user": "Sam"}}'):
            with open(self.path, "w") as handle:
                handle.write(text)
            self.assertEqual(auth.Devices(self.dir).list(), [])


class DeviceRequestTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.app.users.add("Keith", "s3cret-pass")
        self.app.users.add("Sam", "s3cret-pass", "viewer")

    def device(self, user="Sam", cap="admin", name="Den TV"):
        return self.app.devices.create(self.app.users.id_of(user) or user, name, "tv", cap)

    def ask(self, method, path, token=None, body=None, **headers):
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        return self.request(method, path, body, headers=headers)[:2]

    def cookie(self, user):
        return "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of(user) or user))

    def test_a_token_wins_over_being_at_home(self):
        _, token = self.device()
        self.assertEqual(self.ask("GET", "/api/config")[0], 200)
        self.assertEqual(self.ask("GET", "/api/config", token)[0], 403)
        self.assertEqual(self.ask("GET", "/api/config", Authorization="bearer " + token)[0], 403)
        self.assertEqual(self.ask("GET", "/api/version", token)[0], 200)
        self.assertEqual(self.ask("GET", "/api/auth/me", token)[1],
                         {"user": "Sam", "role": "viewer", "local": True, "accounts": True})
        self.assertEqual(self.ask("GET", "/api/config", Authorization="Basic eDp5")[0], 200)   # not a token

    def test_a_wrong_token_is_refused_everywhere(self):
        cookie = self.cookie("Keith")
        for path in ("/api/config", "/api/auth/me", "/stream/x.ts", "/output/m3u/main.m3u", "/", "/healthz"):
            for token in ("nope", ""):
                self.assertEqual(self.ask("GET", path, token)[0], 401, path)
                with remote():
                    self.assertEqual(self.ask("GET", path, token, Cookie=cookie)[0], 401, path)
        self.assertEqual(self.ask("POST", "/api/users", "nope", {"name": "Eve", "password": "s3cret-pass"})[0], 401)
        self.assertEqual(self.app.users.list(), ["Keith", "Sam"])

    def test_a_token_wins_over_the_cookie(self):
        _, token = self.device()
        with remote():
            self.assertEqual(self.ask("GET", "/api/config", token, Cookie=self.cookie("Keith"))[0], 403)

    def test_the_role_is_the_lower_of_the_account_and_the_cap(self):
        for r, role in enumerate(auth.ROLES):
            self.app.users.add(role, "s3cret-pass", role)
            for c, cap in enumerate(auth.ROLES):
                _, token = self.device(role, cap)
                with remote():
                    self.assertEqual(self.ask("GET", "/api/auth/me", token)[1]["role"], auth.ROLES[min(r, c)], (role, cap))
        self.assertIsNone(auth.lower_role(None, "admin"))
        self.assertFalse(auth.role_at_least(auth.lower_role("owner", "admin"), "viewer"))

    def test_a_token_works_through_the_tunnel(self):
        tunnel = servermod.make_server(self.app, "127.0.0.1", 0, tunnel=True)
        threading.Thread(target=tunnel.serve_forever, daemon=True).start()
        self.addCleanup(tunnel.server_close)
        self.addCleanup(tunnel.shutdown)
        self.port, main = tunnel.server_address[1], self.port
        self.addCleanup(setattr, self, "port", main)
        _, token = self.device("Keith")
        self.assertEqual(self.ask("GET", "/api/config")[0], 401)
        self.assertEqual(self.ask("GET", "/api/config", "nope")[0], 401)
        self.assertEqual(self.ask("GET", "/api/config", token)[0], 200)

    def test_a_token_needs_no_origin_check(self):
        device_id, token = self.device("Keith")
        path, body, other = "/api/devices/" + device_id, {"name": "Patio"}, "http://other.example"
        with remote():
            self.assertEqual(self.ask("PUT", path, None, body, Origin=other, Cookie=self.cookie("Keith"))[0], 403)
            self.assertEqual(self.ask("PUT", path, token, body, Origin=other)[0], 200)
        self.assertEqual(self.ask("PUT", path, None, body, Origin=other)[0], 403)

    def test_an_account_change_ends_its_sessions_and_devices(self):
        for method, path, body in (("PUT", "/api/users/sam", {"password": "another-pass"}),
                                   ("PUT", "/api/users/sam/role", {"role": "manager"}),
                                   ("DELETE", "/api/users/sam", None)):
            _, token = self.device()
            _, keith = self.device("Keith")
            cookie = self.cookie("Sam")
            sam = self.app.users.id_of("Sam")
            with remote():
                self.assertEqual(self.ask("GET", "/api/version", token)[0], 200)
                self.assertEqual(self.ask("GET", "/api/version", Cookie=cookie)[0], 200)
            self.assertEqual(self.ask(method, path, None, body)[0], 200)
            with remote():
                self.assertEqual(self.ask("GET", "/api/version", token)[0], 401, path)
                self.assertEqual(self.ask("GET", "/api/version", Cookie=cookie)[0], 401, path)
                self.assertEqual(self.ask("GET", "/api/version", keith)[0], 200)
            self.assertEqual(self.app.devices.list(sam), [])   # an account of that name later gets none back

    def test_a_new_account_gets_nothing_of_an_earlier_one_of_its_name(self):
        _, token = self.device("Pat")   # users.json was removed to start over
        cookie, add = self.cookie("Pat"), {"name": " pat ", "password": "brand-new-pass"}
        with mock.patch.object(auth, "_save", side_effect=OSError("full")):
            self.assertEqual(self.ask("POST", "/api/users", None, add)[0], 500)
        self.assertIsNone(self.app.users.find_name("Pat"))
        self.assertEqual(self.ask("POST", "/api/users", None, add)[0], 200)
        _, sams = self.device("Sam")
        self.assertEqual(self.ask("POST", "/api/users", None, dict(add, name="Sam"))[0], 400)
        with remote():
            self.assertEqual(self.ask("GET", "/api/version", token)[0], 401)
            self.assertEqual(self.ask("GET", "/api/version", Cookie=cookie)[0], 401)
            self.assertEqual(self.ask("GET", "/api/version", sams)[0], 200)   # refused: nobody is signed out

    def test_a_device_whose_account_is_gone_is_refused(self):
        _, token = self.device("Nobody")
        self.assertEqual(self.ask("GET", "/api/version", token)[0], 401)

    def test_devices_are_the_accounts_own(self):
        mine, token = self.device()
        other, admin = self.device("Keith", name="Phone")
        _, capped = self.device("Keith", cap="viewer", name="Kitchen")

        def names(token):
            return [d["name"] for d in self.ask("GET", "/api/devices", token)[1]["devices"]]
        self.assertEqual(names(token), ["Den TV"])
        self.assertEqual(names(capped), ["Phone", "Kitchen"])
        self.assertEqual(names(admin), ["Den TV", "Phone", "Kitchen"])
        self.assertEqual(names(None), ["Den TV", "Phone", "Kitchen"])   # at home
        for device_id in (other, "nope"):
            self.assertEqual(self.ask("PUT", "/api/devices/" + device_id, token, {"name": "x"})[0], 404)
            self.assertEqual(self.ask("DELETE", "/api/devices/" + device_id, token)[0], 404)
        self.assertEqual(self.ask("PUT", "/api/devices/" + mine, token, {"name": ""})[0], 400)
        self.assertEqual(self.ask("PUT", "/api/devices/" + mine, token, {"name": "Patio"})[1]["devices"][0]["name"], "Patio")
        self.assertEqual(self.ask("DELETE", "/api/devices/" + mine, admin)[0], 200)
        self.assertEqual(self.ask("GET", "/api/devices", token)[0], 401)

    def test_a_device_below_its_account_changes_nothing_of_the_account(self):
        phone, _ = self.device("Keith", name="Phone")
        for cap, want in (("viewer", 403), ("manager", 403), ("admin", 200)):
            _, token = self.device("Keith", cap=cap, name="TV")
            for method, path, body in (("PUT", "/api/users/Keith/pin", {"pin": "246824"}), ("DELETE", "/api/users/Keith/pin", None),
                                       ("PUT", "/api/devices/" + phone, {"name": "x"}), ("DELETE", "/api/devices/" + phone, None)):
                self.assertEqual(self.ask(method, path, token, body)[0], want, (cap, path))
        _, token = self.device("Sam", cap="admin")   # switched from an admin's profile: all of Sam's rights
        self.assertEqual(self.ask("PUT", "/api/users/Sam/pin", token, {"pin": "246824"})[0], 200)

    def test_the_audit_log_names_the_device_never_the_token(self):
        device_id, token = self.device()
        with remote():
            self.assertEqual(self.ask("DELETE", "/api/devices/" + device_id, token)[1], {"devices": []})
        rows = audit.read(self.store.data_dir)
        row = next(r for r in rows if r["event"] == "device_revoked")
        self.assertEqual((row["user"], row["name"], row["kind"], row["via"]), ("Sam", "Den TV", "tv", "remote"))
        for secret in (token, auth.Sessions._key(token)):
            self.assertNotIn(secret, json.dumps(rows))


if __name__ == "__main__":
    unittest.main()
