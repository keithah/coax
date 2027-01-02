import os
import shutil
import stat
import tempfile
import unittest
from unittest import mock

from app import auth


class LocalIpTests(unittest.TestCase):
    def test_local_ranges(self):
        for ip in ("127.0.0.1", "::1", "10.1.2.3", "172.16.0.1", "172.31.255.254", "192.168.1.5", "169.254.1.1",
                   "fd12::1", "fe80::1", "100.64.0.1", "100.127.255.254", "::ffff:192.168.1.5"):
            self.assertTrue(auth.is_local_ip(ip), ip)
        for ip in ("8.8.8.8", "100.128.0.1", "172.32.0.1", "2001:4860::1", "::ffff:8.8.8.8", "garbage", "", None):
            self.assertFalse(auth.is_local_ip(ip), ip)


class PasswordTests(unittest.TestCase):
    def test_hash_roundtrip(self):
        stored = auth.hash_password("correct horse")
        self.assertTrue(stored.startswith("scrypt$16384$8$1$"))
        self.assertTrue(auth.verify_password("correct horse", stored))
        self.assertFalse(auth.verify_password("wrong horse", stored))
        self.assertFalse(auth.verify_password("x", "not a hash"))


class StoreTests(unittest.TestCase):
    def test_device_type_before_a_platform_is_known(self):
        for kind, expected in (("tv", "TV"), ("home", "Home device"), ("app", "App")):
            self.assertEqual(auth.platform_label({"kind": kind}), expected)

    def test_device_platform(self):
        for agent, kind, label in (("okhttp/4.12", "tv", "Android TV"), ("okhttp/5", "app", "Android"),
                                   ("Coax/1 CFNetwork/12 Darwin/24", "tv", "tvOS"),
                                   ("Mozilla/5.0 (Tizen 8.0)", "tv", "Samsung"),
                                   ("Mozilla/5.0 (Web0S)", "tv", "LG"),
                                   ("Mozilla/5.0 Chrome/133", "tv", "Web TV"),
                                   ("Mozilla/5.0 Android 11 AFTMM", "tv", "Fire TV"),
                                   ("Mozilla/5.0 Android 13", "app", "Android"),
                                   ("Mozilla/5.0 Windows NT", "app", "Windows"),
                                   ("Kodi/21 after", "tv", "Kodi"),
                                   ("Mozilla/5.0 Android 10 Aftershock", "tv", "Web TV"),
                                   ("Craft/1", "tv", ""), ("", "app", "")):
            self.assertEqual(auth.device_platform(agent, kind), label)

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir)

    def test_users_file_mode_and_no_plain_password(self):
        users = auth.Users(self.dir)
        self.assertTrue(users.empty())
        users.add("Keith", "s3cret-pass")
        path = os.path.join(self.dir, "users.json")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with open(path) as handle:
            self.assertNotIn("s3cret-pass", handle.read())
        self.assertEqual(auth.Users(self.dir).list(), ["Keith"])
        self.assertEqual(users.check("keith", "s3cret-pass"), "Keith")
        self.assertIsNone(users.check("keith", "nope-nope"))
        self.assertIsNone(users.check("nobody", "s3cret-pass"))
        self.assertEqual(users.apps(), [])
        app = users.new_app_password("KEITH")
        self.assertEqual((len(app), users.apps()), (auth.APP_LENGTH, ["Keith"]))
        self.assertEqual(users.check_app("keith", app), "Keith")
        self.assertIsNone(users.check("keith", app))                 # never the account's own password
        self.assertIsNone(users.check_app("keith", "s3cret-pass"))
        with open(path) as handle:
            self.assertNotIn(app, handle.read())
        users.update("keith", password="other-pass")                   # a new account password keeps it
        self.assertEqual(users.check_app("keith", app), "Keith")
        self.assertNotEqual(users.new_app_password("keith"), app)
        self.assertIsNone(users.check_app("keith", app))             # a new one stops the old one
        users.revoke_app_password("keith")
        self.assertEqual(users.apps(), [])

    def test_users_rules(self):
        users = auth.Users(self.dir)
        users.add("Keith", "s3cret-pass")
        with self.assertRaises(ValueError):
            users.add("keith", "another-pass")
        with self.assertRaises(ValueError):
            users.add("Sam", "1234567")
        with self.assertRaises(ValueError):
            users.add("", "long-enough")
        with self.assertRaises(ValueError):
            users.delete("nobody")
        users.update("KEITH", password="new-password")
        self.assertEqual(users.check("Keith", "new-password"), "Keith")
        users.delete("keith")
        self.assertTrue(users.empty())

    def test_session_expiry(self):
        sessions = auth.Sessions(self.dir)
        token = sessions.create("Keith")
        self.assertEqual(sessions.user_for(token), "Keith")
        self.assertIsNone(sessions.user_for("bogus"))
        self.assertIsNone(sessions.user_for(""))
        later = auth.time.time() + auth.SESSION_DAYS * 86400 + 5
        with mock.patch.object(auth.time, "time", return_value=later):
            self.assertIsNone(sessions.user_for(token))

    def test_session_survives_reload(self):
        token = auth.Sessions(self.dir).create("Keith")
        self.assertEqual(auth.Sessions(self.dir).user_for(token), "Keith")
        path = os.path.join(self.dir, "sessions.json")
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with open(path) as handle:
            self.assertNotIn(token, handle.read())

    def test_end_user_ends_sessions(self):
        sessions = auth.Sessions(self.dir)
        a, b, c = sessions.create("Keith"), sessions.create("keith"), sessions.create("Sam")
        sessions.end_user("KEITH")
        self.assertIsNone(sessions.user_for(a))
        self.assertIsNone(sessions.user_for(b))
        self.assertEqual(sessions.user_for(c), "Sam")
        sessions.end(c)
        self.assertIsNone(sessions.user_for(c))


    def test_a_sign_out_that_could_not_be_saved_can_be_tried_again(self):
        for end in (lambda s, token: s.end(token), lambda s, token: s.end_user("Keith")):
            sessions = auth.Sessions(self.dir)
            token = sessions.create("Keith")
            with mock.patch.object(auth, "_save", side_effect=OSError("full")), self.assertRaises(OSError):
                end(sessions, token)
            self.assertEqual(sessions.user_for(token), "Keith")   # as it is on disk
            end(sessions, token)
            self.assertIsNone(auth.Sessions(self.dir).user_for(token))

    def test_platform_hint_is_stable_until_an_explicit_report(self):
        devices = auth.Devices(self.dir)
        _, token = devices.create("Keith", "Phone", "app", "viewer")
        with mock.patch.object(auth, "_save", wraps=auth._save) as save:
            devices.lookup(token, "okhttp/5")
            devices.lookup(token, "Mozilla/5.0")
            devices.lookup(token, "CFNetwork/12", "unknown")
            self.assertEqual(save.call_count, 1)
            self.assertEqual(auth.Devices(self.dir).list()[0]["platform"], "Android")
            devices.lookup(token, reported="iOS")
            devices.lookup(token, "okhttp/5")
            devices.lookup(token, reported="iOS")
            self.assertEqual(save.call_count, 2)
            self.assertEqual(auth.Devices(self.dir).list()[0]["platform"], "iOS")

    def test_a_last_used_time_that_could_not_be_saved_fails_no_request(self):
        sessions, devices = auth.Sessions(self.dir), auth.Devices(self.dir)
        token, (_id, bearer) = sessions.create("Keith"), devices.create("Keith", "Phone", "app", "viewer")
        with mock.patch.object(auth, "TOUCH_EVERY", -1), mock.patch.object(auth, "_save", side_effect=OSError("full")), \
                self.assertLogs("coax.auth", "WARNING"):
            self.assertEqual(sessions.user_for(token), "Keith")
            self.assertEqual(devices.lookup(bearer)["name"], "Phone")


class FailLimitTests(unittest.TestCase):
    def test_fail_limit(self):
        limit = auth.FailLimit()
        now = 1000.0
        with mock.patch.object(auth.time, "monotonic", return_value=now):
            for _ in range(auth.FAIL_LIMIT):
                self.assertFalse(limit.blocked("1.2.3.4"))
                limit.failed("1.2.3.4")
            self.assertTrue(limit.blocked("1.2.3.4"))
            self.assertFalse(limit.blocked("5.6.7.8"))
        with mock.patch.object(auth.time, "monotonic", return_value=now + auth.FAIL_WINDOW + 1):
            self.assertFalse(limit.blocked("1.2.3.4"))
        limit.failed("9.9.9.9")
        limit.clear("9.9.9.9")
        self.assertFalse(limit.blocked("9.9.9.9"))


class FailAttemptTests(unittest.TestCase):
    def test_attempt_checks_and_counts_at_once(self):
        limit = auth.FailLimit()
        with mock.patch.object(auth.time, "monotonic", return_value=1000.0):
            self.assertEqual([limit.attempt("1.2.3.4") for _ in range(auth.FAIL_LIMIT + 2)],
                             [True] * auth.FAIL_LIMIT + [False, False])


class FailKeyTests(unittest.TestCase):
    def test_ipv6_keyed_on_64(self):
        self.assertEqual(auth.FailLimit.key("2001:db8:1:2::5"), auth.FailLimit.key("2001:db8:1:2:ffff::9"))
        self.assertNotEqual(auth.FailLimit.key("2001:db8:1:3::5"), auth.FailLimit.key("2001:db8:1:2::5"))
        self.assertEqual(auth.FailLimit.key("203.0.113.9"), "203.0.113.9")


if __name__ == "__main__":
    unittest.main()
