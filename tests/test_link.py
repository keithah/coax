"""Linking a TV with a code (/client/v1/link): start on the TV, approve by somebody signed in, poll for the token."""
import hashlib
import json
import os
import threading
import unittest
from unittest import mock

from app import auth, clientapi, config, discovery
from tests.test_auth_server import remote
from tests.test_client_api import PASSWORD, ClientApiCase


class LinksTests(unittest.TestCase):
    def setUp(self):
        self.links = auth.Links()

    def test_pair_attempt_refund_is_exact_and_account_budget_is_shared(self):
        limit = auth.PairAttempts()
        with mock.patch.object(auth.time, "monotonic", return_value=0):
            first = limit.reserve("192.0.2.1", "Sam")
            self.assertIsNotNone(first)
        with mock.patch.object(auth.time, "monotonic", return_value=auth.FAIL_WINDOW + 1):
            for i in range(auth.FAIL_LIMIT):
                self.assertIsNotNone(limit.reserve("192.0.2.%s" % i, "Sam"))
            # A successful old request cannot refund any of the current failures.
            limit.refund(first)
            self.assertIsNone(limit.reserve("192.0.2.100", "Sam"))
            self.assertIsNotNone(limit.reserve("192.0.2.100", "Mia"))

    def test_codes(self):
        got = self.links.start("Den TV", "tv", "192.0.2.1")
        self.assertRegex(got["user_code"], "^[%s]{6}$" % auth.APP_ALPHABET)
        self.assertFalse(got["user_code"].isdigit())
        self.assertGreaterEqual(len(got["device_code"]), 43)
        self.assertEqual((got["expires_in"], got["interval"]), (600, 3))

    def test_the_code_as_people_type_it(self):
        code = self.links.start("Den TV", "tv", "192.0.2.1")["user_code"].upper()
        self.assertEqual(self.links.approve(" %s-%s " % (code[:3], code[3:]), "Sam", "viewer"), ("Den TV", "tv"))

    def test_at_most_200_wait_and_the_waiting_ones_stay(self):
        first = self.links.start("Den TV", "tv", "192.0.2.0")
        for i in range(1, auth.LINK_MAX):
            self.assertTrue(self.links.start("Den TV", "tv", "192.0.2.%d" % i))
        self.assertIsNone(self.links.start("Den TV", "tv", "192.0.2.250"))
        self.assertTrue(self.links.approve(first["user_code"], "Sam", "viewer"))
        with mock.patch.object(auth, "LINK_SECONDS", 0):   # they end by themselves
            self.assertIsNone(self.links.approve(first["user_code"], "Sam", "viewer"))
        self.assertTrue(self.links.start("Den TV", "tv", "192.0.2.1"))

    def test_one_address_cannot_take_every_place(self):
        first = self.links.start("Den TV", "tv", "2001:db8::1")
        for i in range(2, 4):
            self.assertTrue(self.links.start("Den TV", "tv", "2001:db8::%d" % i))   # one /64 is one address
        self.assertIsNone(self.links.start("Den TV", "tv", "2001:db8::9"))
        self.assertTrue(self.links.start("Den TV", "tv", "192.0.2.1"))
        self.links.approve(first["user_code"], "Sam", "viewer")   # no longer waiting
        self.assertTrue(self.links.start("Den TV", "tv", "2001:db8::9"))

    def test_a_token_that_could_not_be_saved_is_asked_for_again(self):
        got = self.links.start("Den TV", "tv", "192.0.2.1")
        self.links.approve(got["user_code"], "Sam", "viewer")
        with mock.patch.object(auth, "LINK_POLL", 0):
            with self.assertRaises(OSError):
                self.links.poll(got["device_code"], lambda *args: mock.Mock(side_effect=OSError))
            self.assertEqual(self.links.poll(got["device_code"], lambda *args: lambda: args),
                             ("Sam", "Den TV", "tv", "viewer", "Sam", None, None, None))


class LinkApiTests(ClientApiCase):
    def setUp(self):
        super().setUp()
        self.app.users.add("Mia", PASSWORD, "manager")
        patch = mock.patch.object(auth, "LINK_POLL", 0)
        patch.start()
        self.addCleanup(patch.stop)

    def start(self, device_name="Den TV", kind="tv"):
        return self.ask("POST", "/link/start", body={"device_name": device_name, "kind": kind})

    def poll(self, link):
        return self.ask("POST", "/link/poll", body={"device_code": link["device_code"]})

    def approve(self, code, user=None, token=None, **body):
        # A cookie counts only away from home, which the forwarded-for header makes this one request.
        headers = {"Cookie": "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of(user))),
                   "X-Forwarded-For": "203.0.113.9"} if user else {}
        return self.ask("POST", "/link/approve", token, dict(body, user_code=code), **headers)

    def linked(self, user="Sam", **body):
        link = self.start()[1]
        self.assertEqual(self.approve(link["user_code"], user, **body)[0], 200)
        return link

    def test_a_tv_is_linked(self):
        with remote():
            status, link = self.start(" Den TV ")
            self.assertEqual(status, 200, link)
            self.assertAnswer(link, "link-start")
            status, answer = self.poll(link)
            self.assertAnswer(answer, "link-poll-pending")
            self.assertEqual((status, answer), (200, {"status": "pending"}))
            status, answer = self.approve(link["user_code"].upper(), "Mia", role="recorder")
            self.assertAnswer(answer, "link-approve")
            self.assertEqual((status, answer), (200, {"device_name": "Den TV", "kind": "tv", "user": "Mia", "role": "recorder"}))
            self.assertEqual(self.app.devices.list(), [])   # only the TV itself gets the token
            status, got = self.poll(link)
            self.assertEqual(status, 200)
            self.assertAnswer(got, "link-poll")
            self.assertEqual((got["user"], got["role"]), ("Mia", "recorder"))
            me = self.ask("GET", "/me", got["token"])[1]
            self.assertEqual((me["user"], me["role"], me["device"]),
                             ("Mia", "recorder", {"id": got["device_id"], "name": "Den TV", "kind": "tv"}))
            self.assertEqual(self.poll(link), (200, {"status": "expired"}))   # once
            self.assertEqual(self.approve(link["user_code"], "Mia")[0], 403)
        self.assertEqual([d["cap"] for d in self.app.devices.list()], ["recorder"])
        rows = self.events()   # and no "change" for a poll
        self.assertEqual([(r["event"], r["user"], r.get("name")) for r in rows],
                         [("link_started", "-", "Den TV"), ("link_approved", "Mia", "Den TV"), ("device_added", "Mia", "Den TV"),
                          ("link_failed", "Mia", None)])
        self.assertEqual((rows[1]["role"], rows[1]["account"], rows[2]["kind"]), ("recorder", "Mia", "tv"))
        for secret in (link["user_code"], link["device_code"], got["token"]):
            self.assertNotIn(secret, json.dumps(rows).lower() + json.dumps(rows))

    def test_a_code_works_once(self):
        with remote():
            link = self.linked("Sam")
            self.assertEqual(self.approve(link["user_code"], "Keith")[0], 403)
            self.assertEqual(self.poll(link)[1]["user"], "Sam")

    def test_a_tv_ends_with_the_account_whose_device_approved_it(self):
        """A stored phone that Pat's sign-in had switched to Sam. The TVs it links end with Pat too, and theirs."""
        for method, path, body in (("PUT", "/api/users/Pat", {"password": "another-pass"}),
                                   ("PUT", "/api/users/Pat/role", {"role": "viewer"}), ("DELETE", "/api/users/Pat", None)):
            if not self.app.users.find_name("Pat"):
                self.app.users.add("Pat", PASSWORD)
            self.app.users.set_role("Pat", "admin")
            self.app.link_starts = auth.FailLimit()
            phone = self.app.devices.create(self.app.users.id_of("Sam"), "Phone", "app", "admin",
                                            linked_by=self.app.users.id_of("Pat"))[1]
            token, tokens = phone, []
            for _ in range(2):
                link = self.linked(token=token)
                got = self.poll(link)[1]
                self.assertEqual((got["user"], self.ask("GET", "/me", got["token"])[0]), ("Sam", 200))
                token = got["token"]
                tokens.append(token)
            waiting = self.linked(token=phone)   # approved, not collected yet
            own = self.poll(self.linked("Sam"))[1]["token"]
            seen = json.dumps([self.ask("GET", "/me", token), self.app.devices.list(self.app.users.id_of("Sam"))])
            for secret in ("Pat", self.app.users.id_of("Pat")):   # linked_by holds the id
                self.assertNotIn(secret, seen)
            self.assertEqual(self.request(method, path, body)[0], 200)
            self.assertEqual([self.ask("GET", "/me", t)[0] for t in tokens], [401, 401], path)
            self.assertEqual(self.poll(waiting)[1], {"status": "expired"}, path)
            self.assertEqual(self.ask("GET", "/me", own)[0], 200, path)

    def test_an_approval_that_races_a_password_change_links_nothing(self):
        """The approval was let in before the change and lands at each step of the sign-out: no device is left after it."""
        app = self.app
        for step in ((app.sessions, "end_user"), (app.links, "end_user"), (app.devices, "end_user")):
            for signed_in in ("device", "cookie"):
                app.link_starts = auth.FailLimit()
                app.links.items.clear()
                token = app.devices.create(app.users.id_of("Mia"), "Phone", "app", "manager")[1] if signed_in == "device" else None
                user = None if token else "Mia"
                link, done = self.start()[1], []
                approve = app.links.approve

                def late(*args, **kwargs):   # _identify has passed; the password changes now
                    real = getattr(*step)

                    def ended(name, *keep):
                        real(name, *keep)
                        if not done:
                            done.append(approve(*args, **kwargs))
                            self.poll(link)
                    with mock.patch.object(step[0], step[1], ended):
                        self.assertEqual(self.request("PUT", "/api/users/Mia", {"password": "another-pass"})[0], 200)
                    return done[0] if done else None
                with mock.patch.object(app.links, "approve", late):
                    self.approve(link["user_code"], user, token)
                self.poll(link)
                self.assertEqual(app.devices.list(), [], (step[1], type(step[0]).__name__, signed_in))

    def test_two_polls_at_once_get_one_token(self):
        link, answers = self.linked(None), []
        def poll():
            try:
                answers.append(self.poll(link))
            except Exception as exc:   # else the thread ends with it and the test passes
                answers.append(exc)
        threads = [threading.Thread(target=poll) for _ in range(6)]
        for step in (threading.Thread.start, threading.Thread.join):
            for thread in threads:
                step(thread)
        self.assertEqual(len(answers), 6)
        got = [a for a in answers if a != (200, {"status": "expired"})]
        self.assertEqual([(status, "token" in body) for status, body in got], [(200, True)], answers)
        self.assertEqual(len(self.app.devices.list()), 1)

    def test_an_account_without_a_name_ends_no_waiting_link(self):
        link = self.start()[1]
        for name in ("", "  ", None):
            self.assertEqual(self.request("POST", "/api/users", {"name": name, "password": PASSWORD})[0], 400)
        self.app.links.end_user("")
        self.assertEqual(self.poll(link)[1], {"status": "pending"})

    def test_a_poll_before_the_interval(self):
        with remote(), mock.patch.object(auth, "LINK_POLL", 60):
            link = self.start()[1]
            self.assertEqual(self.poll(link)[1], {"status": "pending"})
            item, = self.app.links.items.values()
            before = dict(item)
            self.assertEqual(self.poll(link)[1], {"status": "slow_down"})
            self.assertEqual(item, before)   # neither the wait nor the link starts again
            self.approve(link["user_code"], "Sam")
            self.assertEqual(self.poll(link)[1], {"status": "slow_down"})   # and the token waits too
            item["polled"] -= 60
            self.assertIn("token", self.poll(link)[1])

    def test_both_codes_end(self):
        with remote():
            link, approved = self.start()[1], self.linked()
            for item in self.app.links.items.values():
                item["started"] -= 600
            self.assertEqual(self.approve(link["user_code"], "Sam")[0], 403)
            for one in (link, approved, {"device_code": "made-up"}, {"device_code": None}, {"device_code": ["x"]}):
                self.assertEqual(self.poll(one), (200, {"status": "expired"}))
        self.assertEqual(self.app.devices.list(), [])

    def test_a_role_above_the_approver_is_refused_and_costs_no_try(self):
        phone = self.login("Keith")[1]["token"]
        self.app.devices._set(self.app.devices.list(self.app.users.id_of("Keith"))[0]["id"], cap="recorder")   # an admin's capped phone
        with remote():
            link = self.start()[1]
            for want, args in ((403, {"user": "Sam", "role": "recorder"}), (403, {"user": "Mia", "role": "admin"}),
                               (403, {"token": phone, "role": "manager"}), (400, {"user": "Sam", "role": "owner"}),
                               (400, {"user": "Sam", "role": ["viewer"]})):
                for _ in range(auth.FAIL_LIMIT // 2):
                    self.assertEqual(self.approve(link["user_code"], **args)[0], want, args)
            self.assertEqual(self.approve(link["user_code"], token=phone)[1]["role"], "recorder")   # its own by default
            self.assertEqual(self.poll(link)[1]["role"], "recorder")

    def test_wrong_codes_count_with_failed_sign_ins(self):
        with remote():
            for i in range(auth.FAIL_LIMIT):
                self.linked()   # a right one gives no tries back
                code = (None, 5, "", "nope00")[i % 4]
                self.app.link_starts.clear("127.0.0.1")
                got = self.login(password="wrong-pass")[0] if i % 2 else self.approve(code, "Sam")[0]
                self.assertEqual(got, 401 if i % 2 else 403)
            link = self.start()[1]
            self.assertEqual(self.approve(link["user_code"], "Sam")[0], 429)
            self.assertEqual(self.login()[0], 429)
        failed = [r for r in self.events() if r["event"] == "link_failed"]
        self.assertEqual(len(failed), auth.FAIL_LIMIT // 2)
        self.assertEqual(set(failed[0]), {"at", "event", "user", "ip", "via"})   # never what was typed

    def test_starts_are_limited(self):
        with remote():
            for args in ({"device_name": ""}, {"device_name": "x" * 65}, {"kind": "fridge"}, {"kind": None}):
                self.assertEqual(self.start(**args)[0], 400, args)
            for _ in range(auth.FAIL_LIMIT - 4):
                self.assertEqual(self.start()[0], 200)
                self.app.links.items.clear()
            status, answer = self.start()
            self.assertEqual(status, 429)
            self.assertAnswer(answer, "error")
            self.assertEqual(self.login()[0], 200)   # its own limit
            self.app.link_starts.clear("127.0.0.1")
            self.assertEqual([self.start()[0] for _ in range(auth.LINK_EACH + 1)], [200] * auth.LINK_EACH + [429])

    def test_discovery_requires_an_account_only_when_first_enabled(self):
        access = {"access": {"remote_discovery": True}}
        self.assertEqual(self.request("PUT", "/api/config", access)[0], 200)
        os.remove(self.app.users.path)
        self.assertEqual(self.request("PUT", "/api/config", access)[0], 200)
        self.assertEqual(self.request("PUT", "/api/config", {"access": {"remote_discovery": False}})[0], 200)
        self.assertEqual(self.request("PUT", "/api/config", access)[0], 400)

    def test_no_accounts(self):
        os.remove(self.app.users.path)
        with remote():
            self.assertEqual(self.start()[0], 403)
            self.assertIs(self.ask("GET", "/server")[1]["accounts"], False)

    def test_a_damaged_accounts_file(self):
        """Not "no accounts": everything says the same, and adding one never replaces the file."""
        keith = self.app.users.id_of("Keith")
        with open(self.app.users.path, "w") as handle:
            handle.write('[{"name": "Keith", "ha')
        with remote():
            self.assertEqual((self.start()[0], self.login()[0]), (503, 503))
            self.assertIs(self.ask("GET", "/server")[1]["accounts"], True)
        phone = self.app.devices.create(keith, "Phone", "app", "admin")[0]
        self.assertEqual(self.request("POST", "/api/users", {"name": "Keith", "password": PASSWORD})[0], 503)
        self.assertEqual([d["id"] for d in self.app.devices.list(keith)], [phone])   # the file may come back
        with self.assertRaises(ValueError):
            self.app.users.add("Keith", PASSWORD)
        with open(self.app.users.path) as handle:
            self.assertEqual(handle.read(), '[{"name": "Keith", "ha')

    def test_an_account_changed_before_the_tv_asks(self):
        for change in (lambda: self.request("PUT", "/api/users/Mia", {"password": "another-pass"}),
                       lambda: self.request("PUT", "/api/users/Mia/role", {"role": "viewer"}),
                       lambda: self.request("DELETE", "/api/users/Mia")):
            with remote():
                link, other = self.linked("Mia"), self.linked("Sam")
            self.assertEqual(change()[0], 200)
            with remote():
                self.assertEqual(self.poll(link)[1], {"status": "expired"})
                self.assertIn("token", self.poll(other)[1])
        self.assertEqual({d["user"] for d in self.app.devices.list()}, {self.app.users.id_of("Sam")})

    def test_at_home_without_a_sign_in_the_default_user_gets_the_tv(self):
        self.app.users.set_pin("Keith", "246824")
        link = self.start()[1]
        status, answer = self.approve(link["user_code"], name="Keith")   # a name is ignored, so no PIN of theirs
        self.assertEqual((status, answer["user"], answer["role"]), (200, "default", "admin"))
        with remote():
            self.assertEqual(self.ask("GET", "/me", self.poll(link)[1]["token"])[1]["user"], "default")
        row = next(r for r in self.events() if r["event"] == "link_approved")
        self.assertEqual((row["user"], row["account"]), ("local", "default"))

    def test_at_home_without_a_sign_in_a_link_gives_what_a_profile_pick_gives(self):
        """The default user is a viewer: so is a device made at home without a sign-in."""
        default = self.app.users.default()["id"]
        self.app.users.set_role(default, "viewer")
        me = lambda got: self.ask("GET", "/me", got["token"])[1]["role"]   # noqa: E731
        link = self.start()[1]
        self.assertEqual(self.approve(link["user_code"], role="admin")[0], 403)
        self.assertEqual(self.approve(link["user_code"])[1]["role"], "viewer")
        got = self.poll(link)[1]
        self.assertEqual((got["role"], me(got)), ("viewer", "viewer"))
        self.app.users.set_role(default, "admin")
        self.assertEqual(me(got), "viewer")   # its cap stays
        self.app.users.set_pin(default, "246824")
        self.assertEqual(self.ask("POST", "/profiles/select", got["token"], {"name": "default", "pin": "246824"})[0], 200)
        self.assertEqual(me(got), "admin")
        self.app.users.set_pin(default, "999999")
        self.assertEqual(me(got), "viewer")

    def test_signed_in_a_name_changes_nothing(self):
        with remote():
            self.assertEqual(self.poll(self.linked("Sam", name="Keith"))[1]["user"], "Sam")

    def test_remote_off_never_registers_and_manual_still_works(self):
        with mock.patch("app.discovery.requests.post") as post:
            self.app.discovery.sync()
            self.assertFalse(self.request("GET", "/api/discovery")[1]["enabled"])
            status, answer = self.approve("7K4M9P2D", "Sam", away=True)
            self.assertEqual(status, 503)
            self.assertIn("Settings > Access", answer["error"])
            self.store.update(lambda c: c["access"].update(remote_discovery=True))
            status, answer = self.approve("7K4M9P2D", "Sam")
            self.assertEqual(status, 503)
            self.assertIn("the public HTTPS address in Settings > Access", answer["error"])
            self.linked()
            post.assert_not_called()

    def test_remote_settings_are_admin_only(self):
        url = "https://tv.example.org"
        access = {"remote_discovery": True, "remote_url": url}
        self.assertEqual(self.request("PUT", "/api/config", {"access": {"remote_discovery": "yes"}})[0], 400)
        self.assertEqual(self.request("PUT", "/api/config", {"access": access})[0], 200)
        cookie = "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of("Mia")))
        with remote():
            for method, body in (("GET", None), ("PUT", {"access": {"remote_discovery": False, "remote_url": ""}})):
                status, result = self.request(method, "/api/config", body, headers={"Cookie": cookie})[:2]
                self.assertEqual(status, 200)
                self.assertNotIn(url, str(result))
        for key, value in access.items():
            self.assertEqual(self.store.get()["access"][key], value)

    def test_public_server_address_requires_opt_in_and_accounts(self):
        tunnel = mock.Mock()
        tunnel.status.return_value = {"state": "connected", "url": "https://tunnel.example"}
        for enabled, accounts in ((False, True), (True, False), (True, True)):
            cfg = {"access": {"remote_discovery": enabled, "remote_url": "https://TV.example:443/"}}
            expected = "https://tv.example" if enabled and accounts else "https://tunnel.example"
            self.assertEqual(clientapi.server_info("id", cfg, accounts, tunnel)["remote_url"], expected)

    def test_invalid_remote_address_is_never_sent_to_discovery(self):
        self.store.update(lambda c: c["access"].update(remote_discovery=True))
        with mock.patch.object(self.app.discovery, "call") as call:
            for url in ("http://tv.example.org", "https://user:pass@tv.example.org", "https://tv.example.org/?t=secret",
                        "https://tv.home.arpa", "https://tv.localdomain",
                        "https://tv.local", "https://127.0.0.1", "https://tv..example.org", "https://tv.example.org:65536", "https://tv.example.org/private", "https://tv.example.org:invalid"):
                status, result = self.request("PUT", "/api/config", {"access": {"remote_url": url}})[:2]
                self.assertEqual(status, 400)
                self.assertNotIn(url, str(result))
                self.app.discovery.sync()
            call.assert_not_called()
            self.store.update(lambda c: c["access"].update(remote_url="https://TV.example.org:443/"))
            self.app.discovery.sync()
            call.assert_called_once_with("/register", id=self.app.identity["id"], url="https://tv.example.org")

    def test_discovery_http_responses(self):
        call = self.app.discovery.call
        with mock.patch.object(discovery.requests, "post") as post:
            resp = post.return_value
            resp.status_code = 400
            self.assertEqual(call("/claim"), {})
            for resp.status_code in (400, 429, 503, 302):
                self.assertRaises(discovery.Unavailable, call, "/register")
            resp.status_code = 200
            resp.json.side_effect = [[], ValueError(), {"proof": "a" * 64}]
            for _ in range(2):
                self.assertRaises(discovery.Unavailable, call, "/claim")
            self.assertEqual(call("/claim"), {"proof": "a" * 64})
            self.assertFalse(post.call_args.kwargs["allow_redirects"])
            post.side_effect = discovery.requests.ConnectionError()
            self.assertRaises(discovery.Unavailable, call, "/claim")
            post.reset_mock()
            with mock.patch.object(discovery, "SERVICE", "http://example.org"):
                self.assertRaises(discovery.Unavailable, call, "/claim")
            post.assert_not_called()

    def test_discovery_retries_unexpected_errors_without_logging_private_details(self):
        service = self.discovery()
        with mock.patch.object(service, "sync", side_effect=[RuntimeError("private"), None]) as sync, \
                mock.patch.object(service.wake, "wait", lambda _: setattr(service, "stopped", sync.call_count >= 2)), \
                self.assertLogs("coax.discovery") as logs:
            service.run()
        self.assertEqual(sync.call_count, 2)
        self.assertNotIn("private", str(logs.output))
        self.assertIn("recovered", logs.output[-1])

    def discovery(self):
        service = self.app.discovery
        self.store.update(lambda c: c["access"].update(remote_discovery=True, remote_url="https://tv.example.org"))
        patch = mock.patch.object(service, "call")
        patch.start()
        self.addCleanup(patch.stop)
        service.sync()
        service.call.reset_mock()
        service.call.return_value = {"proof": hashlib.sha256(("a" * 64).encode()).hexdigest(), "remaining": 600}
        return service

    def test_discovery_shares_the_handle_only_with_signed_in_admins(self):
        service = self.discovery()
        for name, role in ((None, None), ("Sam", "viewer"), ("Mia", "manager"), ("Keith", "admin")):
            headers = {}
            if name:
                headers["Cookie"] = "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of(name)))
            for remote_session in (False, True) if name else (False,):
                if remote_session:
                    headers["X-Forwarded-For"] = "203.0.113.9"
                status, answer = self.request("GET", "/api/discovery", headers=headers)[:2]
                self.assertEqual(status, 200)
                self.assertEqual(answer["signed_role"], role)
                self.assertEqual(answer["signed_user"], name)
                self.assertTrue(answer["active"])
                self.assertEqual(answer["remember"], discovery.SERVICE + "/#" + service.handle if role == "admin" else "")

    def test_admin_device_cannot_get_the_lookup_handle(self):
        self.discovery()
        token = self.app.devices.create(self.app.users.id_of("Keith"), "Phone", "app", "admin")[1]
        headers = {"Authorization": "Bearer " + token, "X-Forwarded-For": "203.0.113.9"}
        status, answer = self.request("GET", "/api/discovery", headers=headers)[:2]
        self.assertEqual(status, 200)
        self.assertTrue(answer["active"])
        self.assertIsNone(answer["signed_role"])
        self.assertIsNone(answer["signed_user"])
        self.assertEqual(answer["remember"], "")

    def test_start_wakes_discovery_on_config_changes(self):
        service = self.app.discovery
        with mock.patch.object(discovery.threading, "Thread") as thread:
            service.start()
            self.assertEqual(thread.call_args.kwargs["target"], service.run)
            thread.return_value.start.assert_called_once_with()
        for enabled in (True, False):
            service.wake.clear()
            self.store.update(lambda c: c["access"].update(remote_discovery=enabled))
            self.assertTrue(service.wake.is_set())

    def test_discovery_withdraws_when_last_account_disappears(self):
        service = self.discovery()
        self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 200)
        service.call.reset_mock()
        os.remove(self.app.users.path)
        service.sync()
        service.call.assert_called_once_with("/remove")
        self.assertFalse(service.active())
        self.assertFalse(self.app.links.items)

    def test_discovery_withdraws_old_address_quietly_while_new_tunnel_starts(self):
        self.store.update(lambda c: c["access"].update(remote_discovery=True))
        for phase in ("starting", "restarting"):
            for initial, replacement in (
                    ("account", {"mode": "account", "hostname": "tv.example.org"}),
                    ("account", {"mode": "free", "url": ""}),
                    ("free", {"mode": "account", "hostname": "tv.example.org"}),
                    ("free", {"mode": "free", "url": ""}),
                    ("free", {"mode": "free", "url": "https://tv.example.org"})):
                with self.subTest(phase=phase, initial=initial, replacement=replacement):
                    service = discovery.Discovery(self.app)
                    with mock.patch.object(self.app, "tunnel") as tunnel, mock.patch.object(service, "call") as call, \
                            mock.patch.object(self.app.links, "cancel_all_remote") as cancel:
                        tunnel.status.return_value = {"state": "connected", "mode": initial,
                                                      "hostname": "old.example.org", "url": "https://old.example.org"}
                        service.sync()
                        self.assertTrue(service.active())
                        call.reset_mock()
                        tunnel.status.return_value = dict(replacement, state=phase)
                        self.assertIsNone(service.sync())
                        self.assertFalse(service.published)
                        cancel.assert_called_once_with()
                        call.assert_called_once_with("/remove")
                        tunnel.status.return_value.update(state="connected", url="https://tv.example.org")
                        service.sync()
                        self.assertEqual(service.active_url(), "https://tv.example.org")

    def test_discovery_waits_for_tunnel_and_disable_is_not_recovery(self):
        service = self.app.discovery
        self.store.update(lambda c: c["access"].update(remote_discovery=True))
        with mock.patch.object(self.app, "tunnel") as tunnel, mock.patch.object(service, "call") as call:
            tunnel.status.return_value = {"state": "starting", "mode": "free"}
            self.assertIsNone(service.sync())
            call.assert_not_called()
            tunnel.status.return_value = {"state": "error", "mode": "free"}

            enabled = iter([False, True, None])

            def advance(_):
                value = next(enabled)
                if value is None:
                    service.stopped = True
                else:
                    tunnel.status.return_value = {"state": "connected", "url": "https://tv.example.org"}
                    self.store.update(lambda c: c["access"].update(remote_discovery=value))

            with mock.patch.object(service.wake, "wait", advance), self.assertLogs("coax.discovery") as logs:
                service.run()
            self.assertEqual(len(logs.output), 1)
            self.assertIn("unavailable", logs.output[0])

    def test_discovery_logs_recovery_after_tunnel_start_or_restart(self):
        self.store.update(lambda c: c["access"].update(remote_discovery=True))
        for phase in ("starting", "restarting"):
            service = discovery.Discovery(self.app)
            state = {"state": "connected", "mode": "account", "hostname": "tv.example.org", "url": "https://tv.example.org"}
            phases = iter([phase, "connected", "connected", None])

            def advance(_):
                state["state"] = next(phases)
                service.stopped = state["state"] is None

            with self.subTest(phase=phase), mock.patch.object(self.app, "tunnel") as tunnel, \
                    mock.patch.object(service, "call") as call, mock.patch.object(service.wake, "wait", advance), \
                    self.assertLogs("coax.discovery") as logs:
                tunnel.status.return_value = state
                if phase == "restarting":
                    service.sync()
                    service.until = 0
                    call.side_effect = [discovery.Unavailable("/register HTTP 503"), {}]
                else:
                    state["state"] = "error"
                service.run()
                self.assertEqual(len(logs.output), 2)
                self.assertIn("unavailable", logs.output[0])
                self.assertIn("recovered", logs.output[1])

    def test_discovery_logs_missing_origin_once_until_recovery(self):
        service = self.app.discovery
        self.store.update(lambda c: c["access"].update(remote_discovery=True))
        urls = iter(["", "https://tv.example.org", "", None])

        def advance(_):
            url = next(urls)
            if url is None:
                service.stopped = True
            else:
                self.store.update(lambda c: c["access"].update(remote_url=url))

        with mock.patch.object(service, "call"), mock.patch.object(service.wake, "wait", advance), \
                self.assertLogs("coax.discovery") as logs:
            service.run()
        self.assertEqual(sum("public HTTPS address" in line for line in logs.output), 2)

    def test_registration_renewal_and_expiry(self):
        with mock.patch.object(discovery.time, "monotonic", return_value=1000) as now:
            service = self.discovery()
            now.return_value = 1114
            service.sync()
            service.call.assert_not_called()
            now.return_value = 1115
            service.sync()
            service.call.assert_called_once_with("/register", id=self.app.identity["id"], url="https://tv.example.org")
            service.call.side_effect = discovery.Unavailable()
            for instant in (1230, 1409, 1410):
                now.return_value = instant
                self.assertRaises(discovery.Unavailable, service.sync)
                self.assertEqual(service.active(), instant < 1410)

    def test_punycode_top_level_domain(self):
        url = "https://tv.example.xn--p1ai"
        self.assertEqual(config.remote_origin(url), url)
        self.assertFalse(config.HOSTNAME_RE.fullmatch("tv.example.xn--p1ai"))
        self.assertFalse(config.remote_origin(url + "-"))

    def test_lost_registration_refunds_the_attempt_and_requests_renewal(self):
        service = self.discovery()
        service.call.side_effect = discovery.Discovery.call.__get__(service)
        service.wake.clear()
        with mock.patch.object(discovery.requests, "post") as post, self.assertLogs("coax.server") as logs:
            post.return_value.status_code = 410
            status, result = self.approve("7K4M9P2D", "Sam")
            self.assertEqual(status, 503)
            self.assertIn("same code", result["error"])
            self.assertTrue(service.wake.is_set())
            self.assertFalse(service.active())
            post.return_value.status_code = 200
            post.return_value.json.return_value = {}
            service.sync()
            self.assertTrue(post.call_args.args[0].endswith("/register"))
        service.call.side_effect = None
        service.call.return_value = {}
        self.assertIn("/claim HTTP 410", str(logs.output))
        self.assertNotIn("7K4M9P2D", str(logs.output))
        for _ in range(auth.FAIL_LIMIT):
            self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 403)

    def test_only_a_rate_limit_before_claim_allows_retrying_the_same_code(self):
        service = self.discovery()
        service.call.side_effect = discovery.Discovery.call.__get__(service)
        with mock.patch.object(discovery.requests, "post") as post:
            limited = mock.Mock(status_code=429)
            claimed = mock.Mock(status_code=200)
            claimed.json.return_value = service.call.return_value
            post.side_effect = [limited, claimed, limited]
            status, result = self.approve("7K4M9P2D", "Sam")
            self.assertEqual(status, 429)
            self.assertIn("same code", result["error"])
            self.assertTrue(service.active())
            status, result = self.approve("7K4M9P2D", "Sam")
            self.assertEqual(status, 503)
            self.assertIn("new code", result["error"])
            self.assertFalse(self.app.links.items)
        service.call.side_effect = None
        service.call.return_value = {}
        for _ in range(auth.FAIL_LIMIT):
            self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 403)

    def test_remote_approval_expires_if_approver_is_blocked(self):
        self.discovery()
        link = {"device_code": "remote:" + "a" * 64}
        self.assertEqual(self.approve("7K4M9P2D", "Mia")[0], 200)
        user = self.app.users.id_of("Mia")
        self.app.users.update(user, blocked=True)
        self.assertEqual(self.poll(link)[1], {"status": "expired"})
        self.app.users.update(user, blocked=False)
        self.assertEqual(self.poll(link)[1], {"status": "expired"})
        self.assertEqual(self.app.devices.list(), [])

    def test_remote_approval_expires_if_profile_is_deleted(self):
        self.discovery()
        user = self.app.users.id_of("Mia")
        profile = self.app.users.add_profile(user, "Family")
        _, token = self.app.devices.create(user, "Phone", "app", "viewer", profile=profile)
        self.assertEqual(self.approve("7K4M9P2D", token=token)[0], 200)
        self.app.users.delete_profile(user, profile)
        self.assertEqual(self.poll({"device_code": "remote:" + "a" * 64})[1], {"status": "expired"})
        self.assertEqual(len(self.app.devices.list()), 1)

    def test_throttled_remote_polls_skip_account_reads(self):
        service = self.discovery()
        link = {"device_code": "remote:" + "a" * 64}
        with mock.patch.object(auth, "LINK_POLL", 60):
            self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 200)
            service.until = 0
            self.assertEqual(self.poll(link)[1], {"status": "pending"})
            for renewed in (False, True):
                if renewed:
                    service.sync()
                with mock.patch.object(self.app.users, "none_made") as missing, \
                        mock.patch.object(self.app.users, "get") as get:
                    self.assertEqual(self.poll(link)[1], {"status": "slow_down"})
                    missing.assert_not_called()
                    get.assert_not_called()
        self.assertEqual(self.poll(link)[1]["user"], "Sam")
        self.assertEqual(self.poll(link)[1], {"status": "expired"})

    def test_remote_account_reads_leave_links_unlocked_and_recheck_revocation(self):
        self.discovery()
        link = {"device_code": "remote:" + "a" * 64}
        users, links = self.app.users, self.app.links
        user = users.id_of("Sam")
        for revoke in (False, True):
            self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 200)
            reads = []

            def check(original):
                def read(*args):
                    reads.append(links.lock.locked())
                    if revoke and not reads[-1]:
                        links.end_user(user)
                    return original(*args)
                return read

            with mock.patch.object(users, "none_made", check(users.none_made)), \
                    mock.patch.object(users, "_all", check(users._all)):
                answer = self.poll(link)[1]
            self.assertTrue(reads)
            self.assertFalse(any(reads))
            if revoke:
                self.assertEqual(answer, {"status": "expired"})
            else:
                self.assertIn("token", answer)

    def test_approved_link_waits_for_renewal_without_extending_its_lifetime(self):
        service = self.discovery()
        link = {"device_code": "remote:" + "a" * 64}
        for reason in ("renew", "expire", "revoke", "ineligible"):
            with self.subTest(reason=reason):
                self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 200)
                service.until = 0
                self.assertEqual(self.poll(link)[1], {"status": "pending"})
                if reason == "expire":
                    for item in self.app.links.items.values():
                        item["started"] -= auth.LINK_SECONDS
                elif reason == "revoke":
                    self.app.links.end_user(self.app.users.id_of("Sam"))
                elif reason == "ineligible":
                    with mock.patch.object(self.app.users, "none_made", return_value=True):
                        self.assertEqual(self.poll(link)[1], {"status": "expired"})
                service.sync()
                if reason == "renew":
                    self.assertEqual(self.poll(link)[1]["user"], "Sam")
                self.assertEqual(self.poll(link)[1], {"status": "expired"})

    def test_default_user_device_cannot_approve_away(self):
        service = self.discovery()
        token = self.poll(self.linked(None))[1]["token"]
        self.assertEqual(self.approve("7K4M9P2D", token=token)[0], 403)
        service.call.assert_not_called()

    def test_sign_out_or_demotion_during_ready_cancels_approval(self):
        service = self.discovery()

        def reply(path, **body):
            if path == "/ready":
                if demote:
                    self.assertEqual(self.request("PUT", "/api/users/Mia/role", {"role": "viewer"})[0], 200)
                else:
                    self.app.sessions.end_user(self.app.users.id_of("Mia"))
            return service.call.return_value

        service.call.side_effect = reply
        for demote in (False, True):
            self.assertEqual(self.approve("7K4M9P2D", "Mia", role="viewer")[0], 403)
            self.assertEqual(self.poll({"device_code": "remote:" + "a" * 64})[1]["status"], "expired")

    def test_wrong_and_duplicate_away_codes_count_toward_limit(self):
        service = self.discovery()
        self.assertEqual(self.approve("abc123", "Sam", away=True)[0], 400)
        service.call.assert_not_called()
        self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 200)
        for _ in range(auth.FAIL_LIMIT):
            status, answer = self.approve("7K4M9P2D", "Sam")
            self.assertEqual(status, 403)
            self.assertIn("already claimed", answer["error"])
            service.call.return_value = {}
        self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 429)
        self.assertEqual(sum(r["event"] == "link_failed" for r in self.events()), auth.FAIL_LIMIT)

    def test_away_approval_cannot_be_redeemed_during_ready_or_after_a_failed_check(self):
        service = self.discovery()
        link = {"device_code": "remote:" + "a" * 64}

        def reply(path, **body):
            if path == "/ready":
                with mock.patch.object(auth, "LINK_POLL", 60):
                    self.assertEqual(self.poll(link)[1]["status"], "pending")
                    self.assertEqual(self.poll(link)[1]["status"], "slow_down")
                if failure == "timeout":
                    raise discovery.Unavailable()
            if path == failure:
                service.published = "https://other.example.org"
            return service.call.return_value

        service.call.side_effect = reply
        for failure in ("/claim", "/ready", "timeout"):
            service.published = "https://tv.example.org"
            self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 503)
            self.assertEqual(self.poll(link)[1]["status"], "expired")

    def test_away_approval_requires_same_address_until_redemption(self):
        service = self.discovery()
        link = {"device_code": "remote:" + "a" * 64}
        local = self.linked()
        for sync in (False, True):
            self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 200)
            self.store.update(lambda c: c["access"].update(remote_url="https://other.example.org"))
            if sync:
                service.sync()
                service.call.assert_called_with("/register", id=self.app.identity["id"], url="https://other.example.org")
            else:
                self.assertEqual(self.poll(link)[1]["status"], "expired")
            self.store.update(lambda c: c["access"].update(remote_url="https://tv.example.org"))
            service.sync()
            self.assertEqual(self.poll(link)[1]["status"], "expired")
        self.assertIn("token", self.poll(local)[1])

    def test_removal_failure_retries_and_cancels_remote_grants_immediately(self):
        service = self.discovery()
        self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 200)
        self.store.update(lambda c: c["access"].update(remote_discovery=False))
        service.call.side_effect = [discovery.Unavailable(), {}]
        self.assertRaises(discovery.Unavailable, service.sync)
        self.assertFalse(service.active())
        self.assertFalse(self.app.links.items)
        service.sync()
        service.sync()
        self.assertEqual(service.call.call_args_list[-2:], [mock.call("/remove")] * 2)

    def test_tunnel_restart_suspends_approvals_until_same_address_registers(self):
        service = self.app.discovery
        link = {"device_code": "remote:" + "a" * 64}
        proof = hashlib.sha256(("a" * 64).encode()).hexdigest()
        self.store.update(lambda c: c["access"].update(remote_discovery=True))
        with mock.patch.object(self.app, "tunnel") as tunnel, \
                mock.patch.object(service, "call", return_value={"proof": proof, "remaining": 600}) as call:
            for mode, outcome in (("account", "resume"), ("free", "changed"),
                                  ("account", "error"), ("account", "off")):
                with self.subTest(outcome=outcome):
                    url = "https://tv.example.org"
                    state = {"mode": mode, "hostname": "tv.example.org" if mode == "account" else "",
                             "state": "connected", "url": url}
                    tunnel.status.return_value = state
                    service.sync()
                    self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 200)
                    call.reset_mock()
                    for phase in ("restarting", "starting"):
                        state.update(state=phase, url="")
                        if mode == "free":
                            self.assertIsNone(service.sync())
                            call.assert_called_once_with("/remove")
                            self.assertEqual(self.poll(link)[1], {"status": "expired"})
                            call.reset_mock()
                            break
                        self.assertEqual(self.poll(link)[1], {"status": "pending"})
                        service.sync()
                        self.assertFalse(service.active())
                        self.assertEqual(self.poll(link)[1], {"status": "pending"})
                        call.assert_not_called()
                    if outcome in ("error", "off"):
                        state.update(state=outcome)
                        service.sync()
                        call.assert_called_once_with("/remove")
                    else:
                        if outcome == "changed":
                            url = "https://other.example.org"
                        state.update(state="connected", url=url)
                        service.sync()
                        call.assert_called_once_with("/register", id=self.app.identity["id"], url=url)
                    if outcome == "resume":
                        self.assertEqual(self.poll(link)[1]["user"], "Sam")
                    self.assertEqual(self.poll(link)[1], {"status": "expired"})

    def test_tunnel_claim_failures_leave_no_usable_grant(self):
        from app.discovery import Unavailable
        service = self.app.discovery
        secret = "a" * 64
        proof = hashlib.sha256(secret.encode()).hexdigest()
        with mock.patch.object(self.app, "tunnel") as tunnel, \
                mock.patch.object(service, "call") as call:
            tunnel.status.return_value = {"state": "connected", "url": "https://tv.example.org"}
            self.store.update(lambda c: c["access"].update(remote_discovery=True))
            service.sync()
            call.assert_called_once_with("/register", id=self.app.identity["id"], url="https://tv.example.org")
            call.side_effect = [Unavailable(), {"proof": proof, "remaining": 600}, Unavailable()]
            for code in ("7K4M9P2D", "9P2D7K4M"):
                self.assertEqual(self.approve(code, "Sam")[0], 503)
                self.assertEqual(self.poll({"device_code": "remote:" + secret})[1]["status"], "expired")
            self.assertEqual(self.poll({"device_code": "remote:\ud800"})[1]["status"], "expired")

    def test_away_approval_requires_tv_secret_and_signed_in_account(self):
        secret = "a" * 64
        proof = hashlib.sha256(secret.encode()).hexdigest()
        service = self.app.discovery
        with mock.patch.object(service, "call", return_value={"proof": proof, "remaining": 600}) as call:
            self.store.update(lambda c: c["access"].update(remote_discovery=True, remote_url="https://tv.example.org"))
            service.sync()
            call.assert_called_once_with("/register", id=self.app.identity["id"], url="https://tv.example.org")
            self.assertEqual(self.approve("7K4M9P2D", away=True)[0], 403)
            self.assertEqual(self.approve("7K4M9P2D", own=True)[0], 401)
            self.assertEqual(self.approve("7K4M9P2D", "Mia", away=True, role="admin")[0], 403)
            self.assertEqual(self.approve("7K4M9P2D", "Mia", own=True)[0], 200)
            call.assert_called_with("/ready", proof=proof, code="7K4M9P2D", version=2)
            self.assertEqual(self.poll({"device_code": "remote:" + proof})[1]["status"], "expired")
            link = {"device_code": "remote:" + secret}
            answer = self.poll(link)[1]
            self.assertEqual((answer["role"], answer["user"]), ("viewer", "Mia"))
            self.assertEqual(self.poll(link)[1]["status"], "expired")
            self.assertEqual(self.approve("9P2D7K4M", "Mia", role="viewer")[0], 200)
            self.store.update(lambda c: c["access"].update(remote_discovery=False))
            self.assertEqual(self.poll(link)[1]["status"], "expired")
            service.sync()
            call.assert_called_with("/remove")
            self.assertFalse(service.active())
            self.assertEqual(self.ask("GET", "/me", answer["token"])[0], 200)

    def test_signed_in_phone_and_home_browser_can_approve_away_codes(self):
        service = self.app.discovery
        with mock.patch.object(service, "call") as call:
            self.store.update(lambda c: c["access"].update(remote_discovery=True, remote_url="https://tv.example.org"))
            service.sync()
            phone = self.login("Sam")[1]["token"]
            self.assertEqual(self.approve("0A23 B45C", token=phone, role="manager")[0], 403)
            for i, name in enumerate(("Sam", "Mia")):
                secret = str(i) * 64
                call.return_value = {"proof": hashlib.sha256(secret.encode()).hexdigest(), "remaining": 600}
                if not i:
                    status, answer = self.approve("0A23 B45C", token=phone, role="viewer")
                else:
                    cookie = "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of(name)))
                    status, answer = self.ask("POST", "/link/approve", body={"user_code": "0A23B45C", "role": "viewer"},
                                              Cookie=cookie)
                self.assertEqual(status, 200, answer)
                self.assertAnswer(answer, "link-approve-away")
                self.assertRegex(answer["device_name"], r"^Remote TV [0-9a-f]{6}$")
                self.assertTrue(answer["away"])
                self.assertEqual(answer["away_url"], "https://tv.example.org")
                got = self.poll({"device_code": "remote:" + secret})[1]
                self.assertEqual((got["user"], got["role"]), (name, "viewer"))
                call.assert_any_call("/claim", code="0A23B45C", version=2)

    def test_remote_v2_approve_only_viewer_and_no_downgrade(self):
        service = self.discovery()
        self.assertEqual(self.approve("7K4M9P2D", "Keith", role="manager")[0], 403)
        service.call.assert_not_called()
        self.assertEqual(self.approve("123456", "Keith", away=True)[0], 400)
        self.assertEqual(self.approve("7k4m-9p2d", "Keith")[0], 200)
        service.call.assert_any_call("/claim", code="7K4M9P2D", version=2)

    def test_remote_v2_viewer_account_cannot_manage_itself_from_paired_tv(self):
        self.discovery()
        self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 200)
        token = self.poll({"device_code": "remote:" + "a" * 64})[1]["token"]
        self.assertNotIn("email", self.ask("GET", "/me", token)[1])
        self.assertEqual(self.ask("PUT", "/me", token, {"email": "test@example.org"})[0], 403)
        self.assertEqual(self.ask("POST", "/me/app-password", token, {})[0], 403)
        self.assertEqual(self.ask("GET", "/profiles", token)[0], 200)

    def test_remote_v2_tv_token_cannot_authorize_another_device(self):
        self.discovery()
        self.assertEqual(self.approve("7K4M9P2D", "Keith")[0], 200)
        token = self.poll({"device_code": "remote:" + "a" * 64})[1]["token"]
        local = self.start()[1]
        self.assertEqual(self.approve(local["user_code"], token=token)[0], 403)
        self.assertEqual(self.approve("9P2D7K4M", token=token)[0], 403)
        self.assertEqual(self.poll(local)[1], {"status": "pending"})

    def test_remote_v2_viewer_ceiling_survives_a_correct_profile_pin(self):
        self.discovery()
        user = self.app.users.id_of("Keith")
        self.app.users.set_pin(user, "246824")
        self.assertEqual(self.approve("7K4M9P2D", "Keith")[0], 200)
        token = self.poll({"device_code": "remote:" + "a" * 64})[1]["token"]
        status, selected = self.ask("POST", "/profiles/select", token, {"id": self.app.users.profile(user, None)["id"], "pin": "246824"})
        self.assertEqual(status, 200)
        self.assertEqual(selected["role"], "viewer")
        self.assertEqual(self.ask("GET", "/me", token)[1]["role"], "viewer")

    def test_remote_v2_revocation_during_directory_redemption(self):
        service = self.discovery()
        phone = self.login("Sam")[1]["token"]
        self.assertEqual(self.approve("7K4M9P2D", token=phone)[0], 200)
        def reply(path, **body):
            if path == "/redeem":
                self.assertEqual(self.ask("POST", "/logout", phone, {})[0], 200)
            return {}
        service.call.side_effect = reply
        self.assertEqual(self.poll({"device_code": "remote:" + "a" * 64})[1], {"status": "expired"})
        self.assertEqual(self.app.devices.list(), [])

    def test_remote_consent_must_match_current_cookie_and_profile_before_claim(self):
        service = self.discovery()
        mia = self.app.users.id_of("Mia")
        headers = {"Cookie": "%s=%s" % (auth.COOKIE, self.app.sessions.create(mia))}
        consent = self.request("GET", "/api/discovery", headers=headers)[1]["pairing"]
        self.assertEqual(consent["expected_user"], "Mia")
        signed = dict(headers, **{"X-Forwarded-For": "203.0.113.9"})
        self.assertEqual(self.request("GET", "/api/auth/me?pairing=1", headers=signed)[1]["pairing"], consent)
        self.assertEqual(consent, self.request("GET", "/api/welcome", headers=headers)[1]["pairing"])
        self.assertEqual(self.approve("7K4M9P2D", "Sam", own=True, **consent)[0], 409)
        kids = self.app.users.add_profile(mia, "Kids")
        _, phone = self.app.devices.create(mia, "Phone", "app", "viewer", profile=kids)
        self.assertEqual(self.approve("7K4M9P2D", token=phone, **consent)[0], 409)
        service.call.assert_not_called()
        consent.update(expected_profile="Kids", expected_profile_id=kids)
        self.assertEqual(self.approve("7K4M9P2D", token=phone, **consent)[0], 200)
        self.assertEqual(next(iter(self.app.links.items.values()))["profile"], kids)

    def test_remote_disable_during_renewal_fences_older_work_even_after_reenable(self):
        service = self.discovery()
        self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 200)
        def toggle(path, **body):
            self.assertEqual(path, "/register")
            for enabled in (False, True):
                self.store.update(lambda c: c["access"].update(remote_discovery=enabled))
            return {}
        service.call.side_effect = toggle
        service.until = 0
        service.sync()
        self.assertFalse(service.active())
        service.call.reset_mock()
        service.call.side_effect = [discovery.Unavailable(), {}, {}]
        self.assertRaises(discovery.Unavailable, service.sync)
        self.assertFalse(service.active())
        service.sync()
        self.assertEqual([call.args[0] for call in service.call.call_args_list], ["/remove", "/remove", "/register"])
        self.assertTrue(service.active())
        self.assertEqual(self.poll({"device_code": "remote:" + "a" * 64})[1], {"status": "expired"})

    def test_withdrawal_outlasts_registration_while_a_ticket_may_still_be_ready(self):
        with mock.patch.object(auth.time, "monotonic", return_value=100) as now:
            service = self.discovery()
            self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 200)
            self.store.update(lambda c: c["access"].update(remote_discovery=False))
            service.call.reset_mock()
            service.call.side_effect = [discovery.Unavailable(), {}, {}]
            self.assertRaises(discovery.Unavailable, service.sync)
            now.return_value = 406  # the registration expired, the ten-minute ticket has not
            self.store.update(lambda c: c["access"].update(remote_discovery=True))
            service.sync()
            self.assertEqual([call.args[0] for call in service.call.call_args_list], ["/remove", "/remove", "/register"])
            self.assertTrue(service.active())
            self.assertFalse(self.app.links.items)

    def test_recovered_tunnel_retries_failed_removal_only_while_tickets_can_survive(self):
        self.store.update(lambda c: c["access"].update(remote_discovery=True))
        for elapsed, calls in ((306, ["/remove", "/register"]), (906, ["/register"])):
            with self.subTest(elapsed=elapsed), mock.patch.object(self.app, "tunnel") as tunnel, \
                    mock.patch.object(auth.time, "monotonic", return_value=100) as now:
                service = discovery.Discovery(self.app)
                service.call = mock.Mock()
                tunnel.status.return_value = {"state": "connected", "url": "https://tv.example.org"}
                service.sync()
                tunnel.status.return_value["state"] = "error"
                service.call.side_effect = discovery.Unavailable()
                self.assertRaises(discovery.Unavailable, service.sync)
                self.assertFalse(service.active())
                service.call.reset_mock(side_effect=True)
                now.return_value += elapsed
                tunnel.status.return_value["state"] = "connected"
                service.sync()
                self.assertEqual([call.args[0] for call in service.call.call_args_list], calls)
                self.assertTrue(service.active())

    def test_remote_disable_during_claim_never_publishes_an_old_approval(self):
        service = self.discovery()
        def toggle(path, **body):
            if path == "/claim":
                for enabled in (False, True):
                    self.store.update(lambda c: c["access"].update(remote_discovery=enabled))
                service.sync()
                return service.call.return_value
            return {}
        service.call.side_effect = toggle
        self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 503)
        self.assertFalse(self.app.links.items)
        self.assertNotIn("/ready", [call.args[0] for call in service.call.call_args_list])

    def test_remote_v2_directory_429_is_retryable_but_not_a_grant(self):
        with mock.patch.object(auth.time, "monotonic", return_value=100) as now:
            service = self.discovery()
            self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 200)
            service.call.reset_mock()
            service.call.side_effect = [discovery.ClaimLimited(), {}]
            link = {"device_code": "remote:" + "a" * 64}
            for instant in (100, 108, 125, 159):
                now.return_value = instant
                self.assertEqual(self.poll(link)[1], {"status": "slow_down"})
            self.assertEqual(service.call.call_count, 1)
            self.assertEqual(self.app.devices.list(), [])
            now.return_value = 160
            self.assertIn("token", self.poll(link)[1])
            self.assertEqual(self.poll(link)[1], {"status": "expired"})

    def test_remote_v2_issuer_cannot_be_evicted_between_check_and_mint(self):
        self.discovery()
        devices = self.app.devices
        original = devices.create
        for issuer in (devices, self.app.sessions):
            if issuer is devices:
                phone = self.login("Sam")[1]["token"]
                self.assertEqual(self.approve("7K4M9P2D", token=phone)[0], 200)
            else:
                self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 200)
            acquired = []

            def try_eviction():
                acquired.append(issuer.lock.acquire(blocking=False))
                if acquired[-1]:
                    issuer.lock.release()

            def create(*args, **kwargs):
                other = threading.Thread(target=try_eviction)
                other.start()
                other.join()
                return original(*args, **kwargs)

            with mock.patch.object(devices, "create", create):
                self.assertIn("token", self.poll({"device_code": "remote:" + "a" * 64})[1])
            self.assertEqual(acquired, [False])

    def test_remote_v2_directory_429_during_renewal_keeps_original_deadline(self):
        service = self.discovery()
        link = {"device_code": "remote:" + "a" * 64}

        def lapse(path, **body):
            service.until = 0
            raise discovery.ClaimLimited()

        for retry in (160, 170):
            service.call.return_value["remaining"] = 70
            with mock.patch.object(auth.time, "monotonic", return_value=100):
                self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 200)
                service.call.side_effect = lapse
                self.assertEqual(self.poll(link)[1], {"status": "pending"})
                service.call.side_effect = None
                service.sync()
            with mock.patch.object(auth.time, "monotonic", return_value=retry):
                answer = self.poll(link)[1]
                if retry < 170:
                    self.assertIn("token", answer)
                else:
                    self.assertEqual(answer, {"status": "expired"})

    def test_remote_v2_enforces_issued_deadline(self):
        service = self.discovery()
        service.call.return_value["remaining"] = 2
        with mock.patch.object(auth.time, "monotonic", return_value=100):
            self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 200)
        with mock.patch.object(auth.time, "monotonic", return_value=102):
            self.assertEqual(self.poll({"device_code": "remote:" + "a" * 64})[1], {"status": "expired"})
        self.assertEqual(self.app.devices.list(), [])

    def test_remote_v2_revoked_approver_cannot_redeem(self):
        service = self.discovery()
        phone = self.login("Sam")[1]["token"]
        self.assertEqual(self.approve("7K4M9P2D", token=phone)[0], 200)
        self.assertEqual(self.ask("POST", "/logout", phone, {})[0], 200)
        self.assertEqual(self.poll({"device_code": "remote:" + "a" * 64})[1], {"status": "expired"})
        self.assertEqual(self.app.devices.list(), [])

    def test_remote_v2_worker_refuses_cancelled_or_uncertain_redemption(self):
        service = self.discovery()
        secret = {"device_code": "remote:" + "a" * 64}
        self.assertEqual(self.approve("7K4M9P2D", "Sam")[0], 200)
        service.call.side_effect = discovery.Unavailable("redemption refused")
        self.assertEqual(self.poll(secret)[1], {"status": "expired"})
        self.assertEqual(self.app.devices.list(), [])
        self.assertEqual(self.poll(secret)[1], {"status": "expired"})

    def test_pairing_pages_do_not_cache_or_log_codes(self):
        session = self.app.sessions.create(self.app.users.id_of("Sam"))
        with remote(), self.assertLogs("coax.server", level="DEBUG") as logs:
            for path in ("/link.html?away=7K4M9P2D", "/login.html?next=%2Flink.html%3Faway%3D7K4M9P2D"):
                _, _, response = self.request("GET", path, headers={"Cookie": "%s=%s" % (auth.COOKIE, session)})
                self.assertEqual(response.getheader("Referrer-Policy"), "no-referrer")
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
        self.assertNotIn("7K4M9P2D", str(logs.output))

    def test_who_may_ask(self):
        with remote():
            link = self.start()[1]
            self.assertEqual(self.approve(link["user_code"])[0], 401)
            self.assertEqual(self.request("GET", "/link.html")[0], 302)
            redirect = self.request("GET", "/link.html?away=0A23B45C&other=ignored")[2].getheader("Location")
            self.assertEqual(redirect, "/login.html?next=%2Flink.html%3Faway%3D0A23B45C")
            for path in ("/link.html", "/link.js"):
                cookie = {"Cookie": "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of("Sam")))}
                self.assertEqual(self.request("GET", path, headers=cookie)[0], 200)


if __name__ == "__main__":
    unittest.main()
