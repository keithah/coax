"""The welcome page's server side: GET /api/welcome, an account's own app password, and approving a TV's code for the
browser's account at home."""
import http.client
import os
import unittest
from unittest import mock

from app import auth
from tests.test_auth_server import remote
from tests.test_client_api import PASSWORD, ClientApiCase


class WelcomeServerTests(ClientApiCase):
    def setUp(self):
        super().setUp()
        self.app.users.add("Mia", PASSWORD, "viewer")
        self.mia = self.app.users.id_of("Mia")
        patch = mock.patch.object(auth, "LINK_POLL", 0)
        patch.start()
        self.addCleanup(patch.stop)

    def cookie(self, name="Mia"):
        """A browser's headers. No X-Forwarded-For: without remote() this request is at home."""
        return {"Cookie": "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of(name)))}

    def welcome(self, **headers):
        return self.request("GET", "/api/welcome", headers=headers)[:2]

    def approve(self, headers, **body):
        link = self.ask("POST", "/link/start", body={"device_name": "Den TV", "kind": "tv"})[1]
        status, answer = self.ask("POST", "/link/approve", body=dict(body, user_code=link["user_code"]), **headers)
        self.assertEqual(status, 200, answer)
        return self.ask("POST", "/link/poll", body={"device_code": link["device_code"]})[1], answer

    def test_welcome_names_the_browsers_account_at_home(self):
        want = {"pairing": {"expected_user": "Mia", "expected_profile": "Mia",
                            "expected_profile_id": self.app.users.profile("Mia", None)["id"]},
                "name": "Mia", "web_player": False, "xtream_user": "Mia"}
        self.assertEqual(self.welcome(**self.cookie()), (200, want))
        with remote():
            self.assertEqual(self.welcome(**self.cookie()), (200, want))
            self.assertEqual(self.welcome()[0], 401)

    def test_welcome_without_an_account(self):
        self.assertEqual(self.welcome(), (401, {"error": "Sign in first."}))
        self.assertEqual(self.welcome(**self.cookie("Keith"))[1]["name"], "Keith")
        headers = self.cookie()
        self.app.users.update("Mia", blocked=True)
        self.assertEqual(self.welcome(**headers), (401, {"error": "Sign in first."}))

    def test_web_player_follows_the_tv_page(self):
        folder = os.path.join(self.store.data_dir, "tv")
        os.makedirs(folder)
        self.assertIs(self.welcome(**self.cookie())[1]["web_player"], False)
        with open(os.path.join(folder, "index.html"), "w") as handle:
            handle.write("tv")
        self.assertIs(self.welcome(**self.cookie())[1]["web_player"], True)

    def page(self, path, **headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("GET", path, headers=headers)
        response = conn.getresponse()
        return response.status, response.getheader("Location")

    def test_the_page_loads_at_home_or_signed_in(self):
        self.assertEqual(self.page("/welcome.html"), (200, None))
        with remote():
            self.assertEqual(self.page("/welcome.html"), (302, "/login.html?next=%2Fwelcome.html"))
            headers = self.cookie()
            for path in ("/welcome.html", "/welcome.js", "/applinks.js"):
                self.assertEqual(self.page(path, **headers), (200, None), path)

    def test_an_account_makes_and_revokes_its_app_password(self):
        for away in (False, True):
            headers = self.cookie()
            with mock.patch.object(auth, "is_local_ip", return_value=not away):
                status, got = self.ask("POST", "/me/app-password", **headers)
                self.assertEqual(status, 200, got)
                self.assertEqual(self.app.users.check_app("Mia", got["password"]), "Mia")
                self.assertEqual(self.ask("DELETE", "/me/app-password", **headers), (200, {}))
                self.assertIsNone(self.app.users.check_app("Mia", got["password"]))

    def test_no_app_password_without_an_account(self):
        for method in ("POST", "DELETE"):
            self.assertEqual(self.ask(method, "/me/app-password"), (403, {"error": "sign in to change your account"}))

    def test_a_limited_tv_makes_no_app_password(self):
        uid = self.app.users.id_of("Keith")
        profile = self.app.users.profile(uid, None)["id"]
        token = self.app.devices.create(uid, "Den TV", "tv", "viewer", profile=profile)[1]
        for method in ("POST", "DELETE"):
            self.assertEqual(self.ask(method, "/me/app-password", token)[0], 403)
        # Nor with a browser's cookie beside its token.
        self.assertEqual(self.ask("POST", "/me/app-password", token, **self.cookie("Keith"))[0], 403)

    def test_own_links_to_the_browsers_account_at_home(self):
        got, answer = self.approve(self.cookie(), own=True)
        self.assertEqual((answer["user"], answer["role"]), ("Mia", "viewer"))
        self.assertEqual((got["user"], got["role"]), ("Mia", "viewer"))
        self.assertEqual([d["user"] for d in self.app.devices.list()], [self.mia])

    def test_without_own_home_links_to_the_default_user(self):
        self.approve(self.cookie())
        self.assertEqual([d["user"] for d in self.app.devices.list()], [self.app.users.default()["id"]])

    def test_own_without_a_signed_in_account_links_nothing(self):
        link = self.ask("POST", "/link/start", body={"device_name": "Den TV", "kind": "tv"})[1]
        ended, blocked = self.cookie(), self.cookie("Sam")
        self.app.sessions.end_user(self.mia)
        self.app.users.update("Sam", blocked=True)
        default = self.app.sessions.create(self.app.users.default()["id"])
        for headers in ({}, ended, blocked, {"Cookie": "%s=%s" % (auth.COOKIE, default)}):
            got = self.ask("POST", "/link/approve", body={"user_code": link["user_code"], "own": True}, **headers)
            self.assertEqual(got, (401, {"error": "Sign in first."}), headers)
        self.assertEqual(self.ask("POST", "/link/poll", body={"device_code": link["device_code"]})[1],
                         {"status": "pending"})
        self.assertEqual(self.app.devices.list(), [])

    def test_a_session_that_ends_during_an_own_approval_links_nothing(self):
        link = self.ask("POST", "/link/start", body={"device_name": "Den TV", "kind": "tv"})[1]
        headers = self.cookie()
        real = self.app.links.approve

        def signed_out(*args):
            self.app.sessions.end_user(self.mia)
            return real(*args)
        with mock.patch.object(self.app.links, "approve", signed_out):
            status = self.ask("POST", "/link/approve", body={"user_code": link["user_code"], "own": True}, **headers)[0]
        self.assertEqual(status, 403)

    def test_a_session_that_ends_after_the_first_look_never_links_to_the_default_user(self):
        link = self.ask("POST", "/link/start", body={"device_name": "Den TV", "kind": "tv"})[1]
        headers = self.cookie()
        real = self.app.sessions.user_for

        def once(token):
            user = real(token)
            self.app.sessions.end_user(self.mia)
            return user
        with mock.patch.object(self.app.sessions, "user_for", once):
            status = self.ask("POST", "/link/approve", body={"user_code": link["user_code"], "own": True}, **headers)[0]
        self.assertIn(status, (401, 403))
        self.assertEqual(self.app.devices.list(), [])


if __name__ == "__main__":
    unittest.main()
