"""The admin routes for invite links, and invites that end with their maker."""
import json
import logging
import os
import re
import threading
import unittest
from unittest import mock

from app import auth, mail
from tests.test_auth_server import remote
from tests.test_server_api import ApiTestCase

PASSWORD = "s3cret-pass"
BASE = "http://10.0.0.2:7780"


class InviteCase(ApiTestCase):
    """Two admins and a Base URL."""

    def setUp(self):
        super().setUp()
        self.users = self.app.users
        self.users.add("Keith", PASSWORD)
        self.users.add("Ann", PASSWORD)
        self.ann = self.users.id_of("Ann")
        self.store.update(lambda cfg: cfg["server"].update(base_url=BASE + "/"))

    def ask(self, method, path, body=None, user="Ann"):
        cookie = "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.users.id_of(user)))
        with remote():
            return self.request(method, path, body, {"Cookie": cookie})[:2]

    def invite(self, user="Ann", **fields):
        body = dict({"name_hint": "Bo", "email": "", "role": "viewer", "grants": {"lineups": "all"}}, **fields)
        status, answer = self.ask("POST", "/api/invites", body, user)
        self.assertEqual(status, 200, answer)
        return answer


class InvitesServerTests(InviteCase):
    def test_an_admin_makes_lists_and_revokes_one(self):
        answer = self.invite()
        prefix = BASE + "/invite.html?code="
        self.assertTrue(answer["link"].startswith(prefix), answer["link"])
        code = answer["link"][len(prefix):]
        row = self.app.invites.look(code)
        self.assertEqual((row, answer["home_only"], answer["invites"]), (answer["invite"], True, [answer["invite"]]))
        self.assertEqual(row["made_by"], self.ann)
        status, listed = self.ask("GET", "/api/invites")
        self.assertEqual((status, listed), (200, {"invites": [row]}))
        with open(self.app.invites.path) as handle:
            key, = json.load(handle)
        self.assertNotIn(code, json.dumps(listed))
        self.assertNotIn(key, json.dumps(listed))
        self.assertEqual(self.ask("DELETE", "/api/invites/" + row["id"]), (200, {"invites": []}))
        self.assertIsNone(self.app.invites.look(code))
        self.assertEqual(self.ask("DELETE", "/api/invites/" + row["id"])[0], 404)

    def test_at_home_the_maker_is_the_default_user(self):
        status, answer, _ = self.request("POST", "/api/invites", {"grants": {"lineups": "all"}})
        self.assertEqual(status, 200, answer)
        self.assertEqual(answer["invite"]["made_by"], self.users.default()["id"])
        self.users.set_role(self.users.default()["id"], "viewer")
        self.assertEqual(self.request("PUT", "/api/users/default/role", {"role": "viewer"})[0], 200)
        self.assertEqual(len(self.app.invites.list()), 1)   # the default user never ends one

    def test_neither_route_takes_an_address_list(self):
        for bad in ("x,sam@example.com", "a@b;c", "<svg/onload=alert(1)>@x"):
            for method, path, body in (("POST", "/api/invites", {"email": bad, "grants": {"lineups": "all"}}),
                                       ("PUT", "/client/v1/me", {"email": bad})):
                self.assertEqual(self.ask(method, path, body),
                                 (400, {"error": "That is not an email address."}), (path, bad))
        self.assertEqual(self.ask("PUT", "/client/v1/me", {"email": "ann@example.com"}),
                         (200, {"email": "ann@example.com"}))

    def test_a_manager_and_a_viewer_cannot(self):
        for role in ("manager", "viewer"):
            self.users.add(role, PASSWORD, role)
            for method, path in (("GET", "/api/invites"), ("POST", "/api/invites"),
                                 ("DELETE", "/api/invites/0123456789ab")):
                self.assertEqual(self.ask(method, path, user=role)[0], 403, (role, method))

    def test_no_admin_account_no_invite(self):
        self.users.delete("Ann")
        self.users.delete("Keith")
        status, answer, _ = self.request("POST", "/api/invites", {"grants": {"lineups": "all"}})
        self.assertEqual((status, answer), (400, {"error": "Make an admin account first."}))
        self.assertEqual(self.app.invites.list(), [])

    def test_a_refused_invite_is_not_stored(self):
        for body in ({}, {"grants": {"cut_add": ["1"]}}, {"grants": {"lineups": "all"}, "role": "owner"}):
            self.assertEqual(self.ask("POST", "/api/invites", body)[0], 400, body)
        self.store.update(lambda cfg: cfg["server"].update(base_url=""))
        self.assertEqual(self.ask("POST", "/api/invites", {"grants": {"lineups": "all"}})[0], 409)
        self.assertEqual(self.app.invites.list(), [])

    def test_changes_to_grants_are_refused_not_dropped(self):
        for key in ("cut_add", "cut_remove", "add_add", "add_remove"):
            status, answer = self.ask("POST", "/api/invites", {"grants": {"lineups": "all", key: ["1"]}})
            self.assertEqual((status, answer), (400, {"error": "An invite takes whole lists."}), key)
        self.assertEqual(self.app.invites.list(), [])

    def test_the_link_uses_a_connected_tunnel(self):
        for state, base, home_only in (("connected", "https://tv.example.com", False), ("starting", BASE, True)):
            self.app.tunnel = mock.Mock(status=lambda state=state: {"state": state, "url": "https://tv.example.com"})
            status, answer, _ = self.request("POST", "/api/invites", {"grants": {"lineups": "all"}})
            self.assertEqual(status, 200, answer)
            self.assertTrue(answer["link"].startswith(base + "/invite.html?code="), answer["link"])
            self.assertEqual(answer["home_only"], home_only)

    def test_invites_end_with_their_maker(self):
        for method, path, body in (("DELETE", "", None), ("PUT", "", {"blocked": True}),
                                   ("PUT", "", {"role": "manager"}), ("PUT", "/role", {"role": "manager"})):
            with self.subTest(method=method, path=path, body=body):
                self.users.add("Max", PASSWORD)
                kept, gone = self.invite()["invite"], self.invite("Max")["invite"]
                self.assertEqual(gone["made_by"], self.users.id_of("Max"))
                status, answer = self.ask(method, "/api/users/Max" + path, body)
                self.assertEqual(status, 200, answer)
                left = [row["id"] for row in self.app.invites.list()]
                self.assertIn(kept["id"], left)
                self.assertNotIn(gone["id"], left)
                if method != "DELETE":
                    self.users.delete("Max")

    def test_a_new_password_or_the_same_role_keeps_them(self):
        self.users.add("Max", PASSWORD)
        self.invite("Max")
        for path, body in (("", {"password": "another-pass"}), ("", {"role": "admin", "blocked": False}),
                           ("/role", {"role": "admin"})):
            self.assertEqual(self.ask("PUT", "/api/users/Max" + path, body)[0], 200)
        self.assertEqual(len(self.app.invites.list()), 1)

    def test_a_restore_ends_the_invites_of_a_maker_it_takes_away(self):
        self.users.add("Max", PASSWORD, "manager")
        status, made, _ = self.request("POST", "/api/backups", {})
        self.assertEqual(status, 200, made)
        self.users.set_role("Max", "admin")
        kept, gone = self.invite()["invite"], self.invite("Max")["invite"]
        os.remove(self.users.path)   # a restore brings back users only to a server without accounts
        name = self.request("GET", "/api/backups")[1]["backups"][0]["name"]
        status, answer, _ = self.request("POST", "/api/backups/%s/restore" % name, {})
        self.assertEqual(status, 200, answer)
        self.assertEqual(self.users.get("Max")["role"], "manager")
        self.assertEqual([row["id"] for row in self.app.invites.list()], [kept["id"]], gone)

    def test_a_deleted_lineup_leaves_the_grants(self):
        self.store.update(lambda cfg: cfg.update(lineups=[dict(cfg["lineups"][0], id="l1", name="One")]
                                                 + cfg["lineups"]))
        row = self.invite(grants={"lineups": ["l1", "main", "nope"]})["invite"]
        self.assertEqual(row["grants"]["lineups"], ["l1", "main"])   # an unknown id is dropped
        self.assertEqual(self.ask("DELETE", "/api/lineups/l1")[0], 200)
        self.assertEqual(self.app.invites.list()[0]["grants"]["lineups"], ["main"])


class AcceptTests(InviteCase):
    def code(self, **fields):
        return self.invite(**fields)["link"].partition("?code=")[2]

    def away(self, path, body):
        with remote():
            return self.request("POST", path, body)

    def look(self, code):
        return self.away("/api/invite/look", {"code": code})[:2]

    def accept(self, code, name="Mia", password="a-long-pass"):
        return self.away("/api/invite/accept", {"code": code, "name": name, "password": password})

    ENDED = (404, {"error": "This invite has ended or was already used."})

    def test_accepting_makes_an_ordinary_account_and_signs_in(self):
        self.store.update(lambda cfg: cfg.update(lineups=[dict(cfg["lineups"][0], id="l1", name="One")]
                                                 + cfg["lineups"]))
        code = self.code(role="recorder", grants={"lineups": ["l1"]}, email="mia@example.com")
        self.assertEqual(self.look(code), (200, {"name_hint": "Bo", "verify": False, "email_hint": ""}))
        status, data, response = self.accept(code)
        self.assertEqual((status, data), (200, {"next": "/welcome.html"}))
        cookie = response.getheader("Set-Cookie")
        self.assertIn(auth.COOKIE + "=", cookie)
        self.assertIn("HttpOnly", cookie)
        token = cookie.partition("=")[2].partition(";")[0]
        mia = self.users.get("Mia")
        self.assertEqual(self.app.sessions.user_for(token), self.users.id_of("Mia"))
        self.assertEqual((mia["role"], mia["grants"]["lineups"], mia["email"]), ("recorder", ["l1"], "mia@example.com"))
        self.assertEqual(self.users.login("Mia", "a-long-pass", lambda name: name), ("Mia", "Mia"))
        self.assertEqual(self.look(code), self.ENDED)
        self.assertEqual(self.accept(code, "Nia")[:2], self.ENDED)
        with open(os.path.join(self.store.data_dir, "audit.jsonl")) as handle:
            audit = handle.read()
        self.assertIn("invite_accepted", audit)
        self.assertNotIn(code, audit)
        self.assertNotIn("a-long-pass", audit)
        self.assertNotIn('"path": "/api/invite/', audit)

    def test_a_taken_name_or_a_short_password_keeps_the_invite(self):
        code = self.code()
        for name, password, words in (("Keith", "a-long-pass", "already an account"), ("Mia", "short", "8 characters"),
                                      ("", "a-long-pass", "1 to 64")):
            status, data, response = self.accept(code, name, password)
            self.assertEqual(status, 400, data)
            self.assertIn(words, data["error"])
            self.assertIsNone(response.getheader("Set-Cookie"))
        self.assertIsNone(self.users.get("Mia"))
        self.assertEqual(self.accept(code)[0], 200)

    def test_a_wrong_code_counts_as_a_failed_sign_in(self):
        code = self.code()
        for _ in range(auth.FAIL_LIMIT + 1):   # a good one gives its try back
            self.assertEqual(self.look(code)[0], 200)
        for n in range(auth.FAIL_LIMIT):
            call = self.look("wrong") if n % 2 else self.accept("wrong")[:2]
            self.assertEqual(call, self.ENDED, n)
        self.assertEqual(self.look("wrong")[0], 429)
        self.assertEqual(self.accept(code)[0], 429)

    def audit(self):
        with open(os.path.join(self.store.data_dir, "audit.jsonl")) as handle:
            return handle.read()

    def test_failed_tries_are_audited_without_secrets(self):
        code = self.code()
        self.assertEqual(self.accept(code, "Keith")[0], 400)   # a taken name and a short password are not failed tries
        self.assertEqual(self.accept(code, password="short")[0], 400)
        self.assertNotIn("invite_failed", self.audit())
        self.look("wrong-link")
        self.away("/api/invite/code", {"code": "wrong-link"})
        self.accept("wrong-link")
        rows = [json.loads(line) for line in self.audit().splitlines()]
        failed = [r for r in rows if r["event"] == "invite_failed"]
        self.assertEqual(len(failed), 3)
        self.assertTrue(all(r["ip"] for r in failed))
        self.store.update(lambda cfg: cfg["mail"].update(verify_invites=True))
        code = self.code(email="mia@example.com")
        mailed = self.app.invites.email_code(self.app.invites.look(code)["id"])
        wrong = "000000" if mailed != "000000" else "111111"
        with remote():
            status = self.request("POST", "/api/invite/accept", {"code": code, "name": "Mia", "password": "a-long-pass",
                                                                  "email_code": wrong})[0]
        self.assertEqual(status, 403)
        text = self.audit()
        self.assertEqual(text.count("invite_code_failed"), 1)
        for secret in ("wrong-link", code, wrong, mailed, "mia@example.com"):
            self.assertNotIn(secret, text)

    def test_an_invite_of_a_demoted_admin_is_refused(self):
        self.users.add("Max", PASSWORD)
        for path in ("/api/invite/look", "/api/invite/accept"):
            self.users.set_role("Max", "admin")
            code = self.code(user="Max")
            self.users.set_role("Max", "manager")   # not by the route, which would end the invite itself
            status, data = self.away(path, {"code": code, "name": "Mia", "password": "a-long-pass"})[:2]
            self.assertEqual((status, data), self.ENDED, path)
            self.assertEqual(self.app.invites.list(), [])
        self.assertIsNone(self.users.get("Mia"))

    def test_the_default_users_invite_needs_an_admin_account_still(self):
        status, answer, _ = self.request("POST", "/api/invites", {"grants": {"lineups": "all"}})
        self.assertEqual(status, 200, answer)
        self.users.delete("Ann")
        self.users.delete("Keith")
        code = answer["link"].partition("?code=")[2]
        self.assertEqual(self.accept(code)[:2], self.ENDED)
        self.assertEqual(self.app.invites.list(), [])
        self.assertIsNone(self.users.get("Mia"))

    def test_the_page_is_open_away_from_home_and_sends_no_referrer(self):
        with remote():
            for path in ("/invite.html?code=abc", "/invite.js"):
                status, _, response = self.request("GET", path)
                self.assertEqual(status, 200, path)
            self.assertEqual(self.request("GET", "/invite.html")[2].getheader("Referrer-Policy"), "no-referrer")
            self.assertEqual(self.request("GET", "/login.html")[2].getheader("Referrer-Policy"), "no-referrer")

    def test_a_failed_account_write_keeps_the_invite(self):
        code = self.code()
        replace = os.replace

        def full(src, dst):
            if str(dst).endswith("users.json"):
                raise OSError(28, "No space left on device")
            return replace(src, dst)
        with mock.patch("os.replace", full), self.assertLogs("coax", logging.ERROR):
            self.assertEqual(self.accept(code)[0], 500)
        self.assertIsNone(self.users.get("Mia"))
        self.assertEqual(self.accept(code)[0], 200)   # the same name too: nothing was half made

    def test_an_error_after_the_account_is_written_does_not_give_the_link_back(self):
        code = self.code()
        replace, close, done = os.replace, os.close, []

        def written(src, dst):
            replace(src, dst)
            done.append(str(dst).endswith("users.json"))

        def failing(fd):
            close(fd)
            if done and done.pop():   # the first close after users.json is in place: its directory's
                raise OSError(5, "Input/output error")
        with mock.patch("os.replace", written), mock.patch("os.close", failing):
            self.assertEqual(self.accept(code)[0], 200)
        self.assertIsNotNone(self.users.get("Mia"))
        self.assertEqual(self.accept(code, "Nia")[:2], self.ENDED)

    def test_two_accepts_at_once_make_one_account(self):
        code = self.code()
        got = []
        with remote():   # one patch around the threads: it is not safe to enter from each
            threads = [threading.Thread(target=lambda n=n: got.append(self.request(
                "POST", "/api/invite/accept", {"code": code, "name": "Mia%d" % n, "password": "a-long-pass"})[0]))
                for n in range(4)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        self.assertEqual(sorted(got), [200, 404, 404, 404])
        self.assertEqual(len([u for u in self.users.detail() if u["name"].startswith("Mia")]), 1)


class VerifyTests(InviteCase):
    """Email verification and mailing the link. mail.send is a recording fake: nothing leaves the machine."""

    WRONG = (403, {"error": "That code is wrong."})
    BROKEN = (400, {"error": "Email is not working on this server. Ask the person who invited you."})

    def setUp(self):
        super().setUp()
        self.sent, self.fail = [], None

        def send(cfg, to, subject, body, timeout=15):
            if self.fail:
                raise mail.MailError(self.fail)
            self.sent.append((to, subject, body))
        patcher = mock.patch.object(mail, "send", send)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.set_mail()

    def set_mail(self, verify=True, tested=True):
        block = {"host": "mail.example.com", "port": 587, "user": "", "password": "", "sender": "coax@example.com"}
        self.store.update(lambda cfg: cfg["mail"].update(block, verify_invites=verify,
                                                         tested=mail.digest(block) if tested else ""))

    def away(self, path, body):
        with remote():
            return self.request("POST", path, body)[:2]

    def made(self, email="mia@example.com"):
        answer = self.invite(email=email)
        return answer["invite"]["id"], answer["link"].partition("?code=")[2]

    def accept(self, code, name="Mia", **more):
        return self.away("/api/invite/accept", dict({"code": code, "name": name, "password": "a-long-pass"}, **more))

    def mailed_code(self, code):
        self.assertEqual(self.away("/api/invite/code", {"code": code}), (200, {}))
        return re.search(r"[0-9]{6}", self.sent[-1][2]).group()

    def logged(self):
        with open(os.path.join(self.store.data_dir, "audit.jsonl")) as handle:
            return handle.read()

    def test_a_new_invite_needs_an_address_while_verification_is_on(self):
        for email in ("", "  ", None):
            status, answer = self.ask("POST", "/api/invites", {"email": email, "grants": {"lineups": "all"}})
            self.assertEqual((status, answer), (400, {"error": "Add their email address: email verification is on."}))
        self.assertEqual(self.app.invites.list(), [])

    def test_accepting_takes_the_mailed_code(self):
        with self.assertLogs(level="DEBUG") as logs:
            logging.getLogger().debug("start")
            _, code = self.made()
            self.assertEqual(self.away("/api/invite/look", {"code": code}),
                             (200, {"name_hint": "Bo", "verify": True, "email_hint": "m***@example.com"}))
            digits = self.mailed_code(code)
            self.assertEqual(self.sent[-1][:2], ("mia@example.com", "Your coax code"))
            wrong = "%06d" % ((int(digits) + 1) % 1000000)
            for more in ({}, {"email_code": wrong}, {"email_code": 5}, {"email_code": "\u00e9"}):
                self.assertEqual(self.accept(code, **more), self.WRONG, more)
            status, answer = self.accept(code, "Keith", email_code=digits)   # a taken name keeps the code good
            self.assertEqual(status, 400, answer)
            self.assertIsNone(self.users.get("Mia"))
            self.assertEqual(self.accept(code, email_code=digits), (200, {"next": "/welcome.html"}))
        for secret in (digits, code, "mia@example.com"):
            self.assertNotIn(secret, self.logged())
            self.assertNotIn(secret, "\n".join(logs.output))
        self.assertNotIn('"path": "/api/invite/', self.logged())

    def test_a_wrong_email_code_counts_as_a_failed_sign_in(self):
        _, code = self.made()
        for _ in range(auth.FAIL_LIMIT):
            self.assertEqual(self.accept(code, email_code="x"), self.WRONG)
        self.assertEqual(self.accept(code, email_code="x")[0], 429)

    def test_an_invite_without_an_address_needs_no_code(self):
        self.set_mail(verify=False)
        _, code = self.made(email="")
        self.set_mail()
        self.assertEqual(self.away("/api/invite/look", {"code": code})[1]["verify"], False)
        self.assertEqual(self.away("/api/invite/code", {"code": code})[0], 400)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.accept(code)[0], 200)

    def test_verification_off_asks_for_nothing(self):
        self.set_mail(verify=False)
        _, code = self.made()
        self.assertEqual(self.away("/api/invite/code", {"code": code})[0], 400)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.accept(code)[0], 200)

    def test_mail_that_stops_working_fails_closed(self):
        _, code = self.made()
        self.set_mail(tested=False)
        self.assertEqual(self.away("/api/invite/look", {"code": code})[1]["verify"], True)
        self.assertEqual(self.away("/api/invite/code", {"code": code}), self.BROKEN)
        self.assertEqual(self.accept(code), self.WRONG)
        self.assertEqual(self.sent, [])
        self.set_mail()   # the refusals cost none of the three sends
        for _ in range(3):
            self.mailed_code(code)

    def test_a_changed_mail_setting_keeps_verification_on_until_a_test_passes(self):
        _, code = self.made()
        status, cfg = self.ask("PUT", "/api/config", {"mail": {"password": "new-mail-pass"}})
        self.assertEqual((status, cfg["mail"]["verify_invites"], cfg["mail"]["tested"]), (200, True, ""))
        self.assertEqual(self.away("/api/invite/code", {"code": code}), self.BROKEN)
        self.assertEqual(self.accept(code), self.WRONG)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.ask("POST", "/api/mail/test", {"to": "ann@example.com"}), (200, {"ok": True}))
        digits = self.mailed_code(code)
        self.assertEqual(self.accept(code, email_code=digits), (200, {"next": "/welcome.html"}))

    def test_a_failed_send_says_why_and_counts_toward_three(self):
        _, code = self.made()
        self.fail = "Could not connect to the mail server."
        for _ in range(3):
            self.assertEqual(self.away("/api/invite/code", {"code": code}), (400, {"error": self.fail}))
        self.assertEqual(self.away("/api/invite/code", {"code": code}),
                         (400, {"error": "Too many codes were sent. Try again in an hour."}))

    def test_no_code_for_an_ended_invite(self):
        self.assertEqual(self.away("/api/invite/code", {"code": "nope"}),
                         (404, {"error": "This invite has ended or was already used."}))
        self.assertEqual(self.sent, [])

    def test_mailing_the_link_replaces_it(self):
        invite_id, old = self.made()
        status, answer = self.ask("POST", "/api/invites/%s/email" % invite_id, {})
        self.assertEqual((status, list(answer), [r["id"] for r in answer["invites"]]), (200, ["invites"], [invite_id]))
        (to, subject, body), = self.sent
        self.assertEqual((to, subject), ("mia@example.com", "Your coax invite"))
        new = re.search(re.escape(BASE) + r"/invite\.html\?code=(\S+)", body).group(1)
        self.assertEqual(self.away("/api/invite/look", {"code": old})[0], 404)
        self.assertEqual(self.away("/api/invite/look", {"code": new})[0], 200)
        self.assertNotIn(new, self.logged())

    def test_a_failed_send_keeps_the_old_link(self):
        invite_id, old = self.made()
        self.fail = "Could not connect to the mail server."
        self.assertEqual(self.ask("POST", "/api/invites/%s/email" % invite_id, {}), (400, {"error": self.fail}))
        self.assertEqual(self.away("/api/invite/look", {"code": old})[0], 200)

    def test_what_cannot_be_mailed(self):
        path = "/api/invites/%s/email"
        self.assertEqual(self.ask("POST", path % "0123456789ab", {})[0], 404)
        self.set_mail(verify=False)
        bare, _ = self.made(email="")
        self.assertEqual(self.ask("POST", path % bare, {}), (400, {"error": "That invite has no email address."}))
        invite_id, _ = self.made()
        self.set_mail(tested=False)
        self.assertEqual(self.ask("POST", path % invite_id, {})[0], 400)
        self.assertEqual(self.sent, [])


if __name__ == "__main__":
    unittest.main()
