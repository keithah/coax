"""The one Plex sign-in (app.guide.plexaccount): kept for the guide, and setting up the Plex server when it is on."""
import os
import stat
import tempfile
import unittest
from unittest import mock

from app import guide
from app.guide import plexaccount, plexguide, plexjob


class Answer:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakePlexTv:
    """plex.tv's sign-in codes: POST /api/v2/pins makes one, GET /api/v2/pins/<id> says whether it was used."""

    def __init__(self):
        self.trust_env = True
        self.token = None        # set once the user has signed in
        self.seen = []

    def post(self, url, **kw):
        self.seen.append(("POST", url, kw.get("headers") or {}))
        return Answer(201, {"id": 42, "code": "abcd"})

    def get(self, url, **kw):
        self.seen.append(("GET", url, kw.get("headers") or {}))
        return Answer(200, {"id": 42, "authToken": self.token})


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = tmp.name
        os.makedirs(os.path.join(self.data, "cache"))
        patch = mock.patch.object(guide, "CACHE_DIR", os.path.join(self.data, "cache"))
        patch.start()
        self.addCleanup(patch.stop)


class SignInTest(Base):
    def setUp(self):
        super().setUp()
        self.tv = FakePlexTv()
        self.done = []
        self.account = plexaccount.Account(self.data, session=self.tv, on_done=lambda: self.done.append(1))

    def test_start_gives_a_sign_in_page_for_the_browser(self):
        got = self.account.start()
        self.assertEqual(got["pin_id"], "42")
        self.assertTrue(got["auth_url"].startswith("https://app.plex.tv/auth#?"))
        self.assertIn("code=abcd", got["auth_url"])

    def test_nothing_is_kept_while_the_user_has_not_signed_in(self):
        pin = self.account.start()["pin_id"]
        self.assertEqual(self.account.poll(pin)["state"], "waiting")
        self.assertEqual(plexguide.account_token(), "")
        self.assertEqual(self.done, [])

    def test_the_token_is_kept_once_the_user_signed_in(self):
        pin = self.account.start()["pin_id"]
        self.tv.token = "tok-account"
        got = self.account.poll(pin)
        self.assertEqual(got["state"], "done")
        self.assertNotIn("tok-account", got["message"])
        self.assertEqual(plexguide.account_token(), "tok-account")
        self.assertEqual(self.done, [1])

    def test_the_kept_token_is_readable_by_coax_only(self):
        plexguide.save_account("tok-account")
        mode = stat.S_IMODE(os.stat(plexguide.account_path()).st_mode)
        self.assertEqual(mode, 0o600)

    def test_two_sign_ins_finishing_at_once_never_write_through_one_file(self):
        opened = []
        real = os.replace
        with mock.patch.object(plexguide.os, "replace", lambda src, dst: (opened.append(src), real(src, dst))):
            plexguide.save_account("one")
            plexguide.save_account("two")
        self.assertEqual(len(set(opened)), 2)
        self.assertEqual(plexguide.account_token(), "two")
        self.assertEqual(os.listdir(os.path.dirname(plexguide.account_path())), ["plex-account.json"])

    def test_a_write_that_fails_leaves_no_file_behind(self):
        with mock.patch.object(plexguide.json, "dump", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                plexguide.save_account("one")
        self.assertEqual(os.listdir(os.path.dirname(plexguide.account_path())), [])

    def test_an_unknown_sign_in_is_an_error(self):
        self.assertEqual(self.account.poll("7")["state"], "error")

    def test_sign_out_forgets_the_token(self):
        plexguide.save_account("tok-account")
        self.account.sign_out()
        self.assertEqual(plexguide.account_token(), "")
        self.assertFalse(os.path.exists(plexguide.account_path()))
        self.account.sign_out()     # twice is fine

    def signed_in(self, setup):
        account = plexaccount.Account(self.data, session=self.tv, on_done=lambda: self.done.append(1), setup=setup)
        pin = account.start()["pin_id"]
        self.tv.token = "tok-account"
        return account.poll(pin)

    def test_the_same_sign_in_sets_up_the_plex_server(self):
        seen = []
        got = self.signed_in(lambda token: seen.append(token) or "Connected: Coax is in your Plex account.")
        self.assertEqual(seen, ["tok-account"])
        self.assertEqual((got["state"], got["message"]), ("done", "Connected: Coax is in your Plex account."))
        self.assertEqual(plexguide.account_token(), "tok-account")

    def test_without_a_plex_server_it_is_only_a_sign_in(self):
        got = self.signed_in(lambda token: None)
        self.assertEqual(got["state"], "done")
        self.assertIn("Signed in", got["message"])

    def test_a_plex_server_that_cannot_be_set_up_still_leaves_the_sign_in(self):
        def setup(token):
            raise plexaccount.connect.ConnectError("the sidecar did not answer")
        got = self.signed_in(setup)
        self.assertEqual(got["state"], "error")
        self.assertIn("Signed in to Plex", got["message"])
        self.assertIn("the sidecar did not answer", got["message"])
        self.assertEqual(plexguide.account_token(), "tok-account")
        self.assertEqual(self.done, [1])        # the guide still starts


class WhichTokenTest(Base):
    def token(self, sidecar):
        with mock.patch.object(plexguide, "sidecar_token", lambda config: sidecar):
            return plexguide.token({})

    def test_none_without_any_sign_in(self):
        self.assertEqual(self.token(""), "")

    def test_the_kept_sign_in_without_a_plex_server(self):
        plexguide.save_account("tok-account")
        self.assertEqual(self.token(""), "tok-account")

    def test_the_kept_sign_in_comes_first(self):
        plexguide.save_account("tok-account")
        self.assertEqual(self.token("tok-server"), "tok-account")

    def test_a_plex_server_connected_before_sign_ins_were_kept_still_works(self):
        self.assertEqual(self.token("tok-server"), "tok-server")

    def test_the_daily_cleanup_keeps_the_sign_in(self):
        from app import cleanup
        plexguide.save_account("tok-account")
        old = 946684800     # the file's age must not matter
        os.utime(plexguide.account_path(), (old, old))
        cleanup.run({"plex_guide": {"enabled": False}}, self.data, tmp_dir=os.path.join(self.data, "tmp"))
        self.assertEqual(plexguide.account_token(), "tok-account")

    def test_a_broken_token_file_is_no_sign_in(self):
        with open(plexguide.account_path(), "w") as handle:
            handle.write("{not json")
        self.assertEqual(plexguide.account_token(), "")


class StatusTest(Base):
    CONFIG = {"plex_guide": {"enabled": True}, "channels": []}

    def status(self, sidecar):
        with mock.patch.object(plexguide, "sidecar_token", lambda config: sidecar):
            return plexjob.status(self.CONFIG)

    def test_not_connected_without_any_sign_in(self):
        got = self.status("")
        self.assertEqual((got["connected"], got["via"]), (False, ""))

    def test_connected_by_the_account(self):
        plexguide.save_account("tok-account")
        got = self.status("")
        self.assertEqual((got["connected"], got["via"]), (True, "account"))

    def test_connected_by_the_plex_server_alone(self):
        got = self.status("tok-server")
        self.assertEqual((got["connected"], got["via"]), (True, "server"))

    def test_the_kept_sign_in_is_named_first(self):
        plexguide.save_account("tok-account")
        self.assertEqual(self.status("tok-server")["via"], "account")

    def test_the_status_never_holds_a_token(self):
        plexguide.save_account("tok-account")
        self.assertNotIn("tok-", repr(self.status("tok-server")))

    def test_the_job_reads_the_stations_with_the_account(self):
        plexguide.save_account("tok-account")
        used = []
        config = dict(self.CONFIG, gracenote={"regions": [{"country": "USA", "postal": "10001"}]})
        with mock.patch.object(plexguide, "sidecar_token", lambda config: ""), \
                mock.patch.object(plexjob, "own_programs", lambda start, stop: {}), \
                mock.patch.object(plexguide, "region_stations", lambda config, token, now=None: used.append(token) or []):
            plexjob.run(config)
        self.assertEqual(used, ["tok-account"])


if __name__ == "__main__":
    unittest.main()
