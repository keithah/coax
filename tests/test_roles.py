import json
import os
import shutil
import tempfile
import unittest

from app import auth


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


if __name__ == "__main__":
    unittest.main()
