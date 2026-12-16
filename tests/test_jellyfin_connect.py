"""Jellyfin sign-in and setup: Quick Connect against a fake Jellyfin, Disconnect, the folder check."""

import copy
import json
import os
import shutil
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from app import config as configmod
from app import jellyfin as jf

TOKEN = "qc-token"


class FakeJellyfin:
    """Quick Connect, the user's sign-in and the directory listing, enough to follow coax's calls."""

    def __init__(self, folder):
        self.folder = folder            # what Jellyfin sees at /media/coax: coax's folder when the mounts agree
        self.approved = False
        self.admin = True
        self.calls = []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, body=None):
                data = json.dumps(body).encode() if body is not None else b""
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _handle(self):
                url = urlsplit(self.path)
                query = {k: v[0] for k, v in parse_qs(url.query).items()}
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                fake.calls.append((self.command, url.path, query, body, self.headers.get("X-Emby-Authorization")))
                route = (self.command, url.path)
                if route == ("POST", "/QuickConnect/Initiate"):
                    return self._send(200, {"Code": "123456", "Secret": "s3cr3t"})
                if route == ("GET", "/QuickConnect/Connect"):
                    if query.get("Secret") != "s3cr3t":
                        return self._send(404)
                    return self._send(200, {"Authenticated": fake.approved, "Code": "123456"})
                if route == ("POST", "/Users/AuthenticateWithQuickConnect"):
                    if not fake.approved or (body or {}).get("Secret") != "s3cr3t":
                        return self._send(401)
                    return self._send(200, {"AccessToken": TOKEN, "User": {
                        "Name": "dave", "Policy": {"IsAdministrator": fake.admin}}})
                if self.headers.get("X-Emby-Token") != TOKEN:
                    return self._send(401)
                if route == ("POST", "/Sessions/Logout"):
                    return self._send(204)
                if route == ("GET", "/Environment/DirectoryContents"):
                    if query.get("path") != "/media/coax":
                        return self._send(404)
                    names = sorted(os.listdir(fake.folder)) if os.path.isdir(fake.folder) else []
                    return self._send(200, [{"Name": n, "Path": "/media/coax/" + n, "Type": "File"} for n in names])
                return self._send(404)

            do_GET = do_POST = _handle

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def called(self, path):
        return [c for c in self.calls if c[1] == path]


class Store:
    """The config store's get and update (validated like the real one)."""

    def __init__(self, cfg):
        self.cfg = cfg

    def get(self):
        return self.cfg

    def update(self, mutate):
        cfg = copy.deepcopy(self.cfg)
        result = mutate(cfg)
        configmod.validate(cfg)
        self.cfg = cfg
        return result


class ConnectTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.folder = os.path.join(self.tmp, "jellyfin")
        os.makedirs(self.folder)
        self.fake = FakeJellyfin(self.folder)
        cfg = configmod.default_config()
        cfg["jellyfin"].update(folder=self.folder)
        self.store = Store(cfg)
        self.jelly = jf.Jellyfin(self.store, self.tmp)

    def tearDown(self):
        self.fake.close()
        shutil.rmtree(self.tmp)

    def settings(self):
        return self.store.get()["jellyfin"]

    def test_quick_connect_keeps_the_token_of_an_administrator(self):
        start = self.jelly.quick_connect(self.fake.url + "/")
        self.assertEqual(start["code"], "123456")
        self.assertEqual(self.jelly.quick_connect_poll(start["id"])["state"], "waiting")
        self.assertEqual(self.settings()["token"], "")
        self.fake.approved = True
        done = self.jelly.quick_connect_poll(start["id"])
        self.assertEqual(done, {"state": "done", "message": "", "user": "dave"})
        self.assertEqual(self.settings()["token"], TOKEN)
        self.assertEqual(self.settings()["url"], self.fake.url)
        self.assertEqual(self.settings()["user"], "dave")
        # coax names itself with this install's device id, the same on every call.
        auths = {c[4] for c in self.fake.calls}
        self.assertEqual(len(auths), 1)
        self.assertIn('Client="coax"', auths.pop())
        # The code is used once.
        self.assertEqual(self.jelly.quick_connect_poll(start["id"])["state"], "error")
        # The token is masked like the API key.
        self.assertEqual(configmod.mask(self.store.get())["jellyfin"]["token"], configmod.MASK)

    def test_a_user_who_is_not_an_administrator_is_refused(self):
        self.fake.approved, self.fake.admin = True, False
        start = self.jelly.quick_connect(self.fake.url)
        answer = self.jelly.quick_connect_poll(start["id"])
        self.assertEqual(answer["state"], "error")
        self.assertIn("administrator", answer["message"])
        self.assertEqual(self.settings()["token"], "")
        self.assertEqual(len(self.fake.called("/Sessions/Logout")), 1)   # the session it got is ended

    def test_an_unknown_code_and_a_missing_address(self):
        self.assertEqual(self.jelly.quick_connect_poll("nope")["state"], "error")
        with self.assertRaises(jf.JellyfinError):
            self.jelly.quick_connect("")

    def test_disconnect_forgets_the_token_and_an_api_key_stays(self):
        self.store.cfg["jellyfin"].update(url=self.fake.url, token=TOKEN, user="dave", api_key="key", enabled=True)
        self.jelly.disconnect()
        self.assertEqual((self.settings()["token"], self.settings()["user"]), ("", ""))
        self.assertEqual(self.settings()["api_key"], "key")
        self.assertTrue(self.settings()["enabled"])
        self.assertEqual(len(self.fake.called("/Sessions/Logout")), 1)

    def test_disconnect_without_an_api_key_switches_jellyfin_off(self):
        # Live-only (and combined) setups too: with no credential left, validation refuses
        # enabled/live_enabled, so disconnect must clear both in the same save or the
        # token survives a session Jellyfin was just told to end.
        self.store.cfg["jellyfin"].update(url=self.fake.url, token=TOKEN, enabled=True, live_enabled=True)
        self.jelly.disconnect()
        self.assertFalse(self.settings()["enabled"])
        self.assertFalse(self.settings()["live_enabled"])
        self.assertEqual(self.settings()["token"], "")

    def test_disconnect_does_not_undo_a_sign_in_landing_during_logout(self):
        # A Quick Connect sign-in completing while the logout call runs writes a newer
        # token; disconnect must clear only the session it logged out, not that one.
        self.store.cfg["jellyfin"].update(url=self.fake.url, token=TOKEN, enabled=True, live_enabled=True)

        def logout(url, token):
            self.store.update(lambda c: c["jellyfin"].update(token="fresh-token", user="amy"))

        self.jelly._logout = logout
        self.jelly.disconnect()
        self.assertEqual(self.settings()["token"], "fresh-token")
        self.assertTrue(self.settings()["enabled"])
        self.assertTrue(self.settings()["live_enabled"])

    def test_folder_check_sees_the_shared_folder_and_cleans_up(self):
        self.store.cfg["jellyfin"].update(url=self.fake.url, token=TOKEN)
        answer = self.jelly.check_folder()
        self.assertTrue(answer["ok"], answer)
        self.assertEqual(os.listdir(self.folder), [])
        listing = self.fake.called("/Environment/DirectoryContents")
        self.assertEqual(listing[0][2]["path"], "/media/coax")

    def test_folder_check_names_both_paths_when_the_mounts_differ(self):
        self.store.cfg["jellyfin"].update(url=self.fake.url, token=TOKEN)
        self.fake.folder = os.path.join(self.tmp, "elsewhere")
        os.makedirs(self.fake.folder)
        answer = self.jelly.check_folder()
        self.assertFalse(answer["ok"])
        self.assertIn(self.folder, answer["message"])
        self.assertIn("/media/coax", answer["message"])
        self.assertEqual(os.listdir(self.folder), [])

    def test_folder_check_needs_a_sign_in_and_a_mounted_folder(self):
        self.assertFalse(self.jelly.check_folder()["ok"])
        self.store.cfg["jellyfin"].update(url=self.fake.url, token=TOKEN, folder=os.path.join(self.tmp, "missing"))
        answer = self.jelly.check_folder()
        self.assertFalse(answer["ok"])
        self.assertIn("not mounted", answer["message"])

    def test_the_api_key_takes_precedence_over_a_saved_token(self):
        # A saved API key is the credential provisioning uses (it carries the admin
        # rights); the Quick Connect token is the fallback when no key is saved.
        self.store.cfg["jellyfin"].update(api_key="key")
        self.assertEqual(jf.token_of(self.settings()), "key")
        self.store.cfg["jellyfin"].update(token=TOKEN)
        self.assertEqual(jf.token_of(self.settings()), "key")
        self.store.cfg["jellyfin"].update(api_key="")
        self.assertEqual(jf.token_of(self.settings()), TOKEN)


if __name__ == "__main__":
    unittest.main()
