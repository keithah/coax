"""Sign-in, the tunnel port and the audit log, against the real HTTP server."""
import http.client
import json
import os
import threading
import time
import types
import unittest
import urllib.parse
from unittest import mock

from tests.test_server_api import ApiTestCase
from app import audit
from app import auth
from app import config as configmod
from app import main
from app import server as servermod


def remote():
    """Every connecting address counts as outside the home network."""
    return mock.patch.object(auth, "is_local_ip", return_value=False)


class AuthServerTests(ApiTestCase):
    def setUp(self):
        super().setUp()
        self.tunnel = None

    def tearDown(self):
        if self.tunnel:
            self.tunnel.shutdown()
            self.tunnel.server_close()
        super().tearDown()

    def start_tunnel(self):
        self.tunnel = servermod.make_server(self.app, "127.0.0.1", 0, tunnel=True)
        threading.Thread(target=self.tunnel.serve_forever, daemon=True).start()
        return self.tunnel.server_address[1]

    def raw(self, method, path, body=None, headers=None, port=None):
        conn = http.client.HTTPConnection("127.0.0.1", port or self.port, timeout=10)
        data = json.dumps(body).encode() if body is not None else None
        hdrs = dict({"Content-Type": "application/json"} if data else {}, **(headers or {}))
        conn.request(method, path, body=data, headers=hdrs)
        res = conn.getresponse()
        raw = res.read()
        conn.close()
        payload = json.loads(raw) if res.getheader("Content-Type", "").startswith("application/json") else raw
        return res.status, payload, res

    def login(self, name="Keith", password="s3cret-pass", port=None, headers=None):
        status, data, res = self.raw("POST", "/api/auth/login", {"name": name, "password": password}, headers, port)
        cookie = (res.getheader("Set-Cookie") or "").split(";")[0]
        return status, data, res, cookie

    def entries(self, event=None, at_least=0):
        # A change is audited right after its answer is sent, so wait a moment for its line.
        for _ in range(50):
            rows = [r for r in audit.read(self.store.data_dir) if event is None or r["event"] == event]
            if len(rows) >= at_least:
                return rows
            time.sleep(0.02)
        return rows

    def test_local_never_checked(self):
        status, _, _ = self.raw("GET", "/api/config", headers={"Cookie": "coax_session=bogus"})
        self.assertEqual(status, 200)
        self.assertEqual(self.raw("GET", "/api/auth/me")[1], {"user": "local", "role": "admin", "local": True, "accounts": False})

    def test_no_page_can_be_framed(self):
        def headers(path, **sent):
            _, _, res = self.raw("GET", path, headers=sent)
            return res.status, res.getheader("X-Frame-Options"), res.getheader("Content-Security-Policy"), res.getheader("ETag")
        for path in ("/", "/index.html", "/login.html", "/link.html?code=k7m2xq"):
            status, *want = headers(path)
            self.assertEqual((status, want[:2]), (200, ["DENY", "frame-ancestors 'none'"]), path)
            self.assertEqual(headers(path, **{"If-None-Match": want[2]}), (304, *want), path)

    def test_remote_needs_session(self):
        with remote():
            status, data, _ = self.raw("GET", "/api/config")
            self.assertEqual(status, 401)
            self.assertIn("error", data)
            status, _, res = self.raw("GET", "/")
            self.assertEqual(status, 302)
            self.assertEqual(res.getheader("Location"), "/login.html?next=%2F")
            for path, want in (("/link.html?code=k7m2xq", "%2Flink.html%3Fcode%3Dk7m2xq"), ("/link.html?code=a%0d%0ab", "%2Flink.html"),
                               ("/link.html?code=" + "a" * 13, "%2Flink.html"), ("/?code=k7m2xq", "%2F")):
                self.assertEqual(self.raw("GET", path)[2].getheader("Location"), "/login.html?next=" + want)
            self.assertEqual(self.raw("GET", "/?tv=1&extra=ignored")[2].getheader("Location"),
                             "/login.html?next=%2F%3Ftv%3D1&tv=1")
            self.assertEqual(self.raw("GET", "/?tv=1%0d%0a")[2].getheader("Location"), "/login.html?next=%2F")
            for path in ("/healthz", "/login.html", "/login.js", "/remote.js", "/app.css", "/brand/coax-icon.svg",
                         "/vendor/fonts/InterVariable.woff2"):
                self.assertEqual(self.raw("GET", path)[0], 200, path)
            self.assertEqual(self.raw("GET", "/stream/abc.ts")[0], 401)
            self.assertEqual(self.raw("GET", "/api/auth/me")[1], {"user": None, "role": None, "local": False, "accounts": False})
            status, data, _, _ = self.login()
            self.assertEqual(status, 403)
            self.assertIn("Users page", data["error"])
        self.app.users.add("Keith", "s3cret-pass")
        with remote():
            status, data, _, cookie = self.login("keith")
            self.assertEqual((status, data), (200, {"user": "Keith"}))
            self.assertEqual(self.raw("GET", "/api/config", headers={"Cookie": cookie})[0], 200)
            self.assertEqual(self.raw("GET", "/api/auth/me", headers={"Cookie": cookie})[1]["user"], "Keith")
            self.assertEqual(self.raw("POST", "/api/auth/logout", headers={"Cookie": cookie})[0], 200)
            self.assertEqual(self.raw("GET", "/api/config", headers={"Cookie": cookie})[0], 401)
        self.assertEqual([r["event"] for r in self.entries() if r["event"] != "change"], ["logout", "login"])

    def test_a_name_from_elsewhere_is_not_home(self):
        """DNS rebinding: a page elsewhere points its own name at coax, and its browser asks from the home network."""
        for host in ("evil.example:7780", "evil.example", "192.168.1.5.evil.example", "coax.local.evil.example"):
            self.assertEqual(self.raw("GET", "/api/config", headers={"Host": host})[0], 401, host)
            self.assertEqual(self.raw("POST", "/api/users", {"name": "Eve", "password": "s3cret-pass"},
                                      headers={"Host": host, "Origin": "http://" + host})[0], 401, host)
        self.assertTrue(self.app.users.empty())
        for host in ("192.168.1.5:7780", "[::1]:7780", "localhost:7780", "tower:7780", "coax.local", "tower.lan:7780",
                     "box.tail1234.ts.net:7780"):
            self.assertEqual(self.raw("GET", "/api/config", headers={"Host": host})[0], 200, host)
        self.app.store.update(lambda c: c.setdefault("server", {}).update(base_url="http://tv.example.com:7780"))
        self.assertEqual(self.raw("GET", "/api/config", headers={"Host": "tv.example.com:7780"})[0], 200)
        self.app.store.update(lambda c: c["server"].update(base_url="http://tv.example.com.:7780"))
        self.assertEqual(self.raw("GET", "/api/config", headers={"Host": "tv.example.com:7780"})[0], 200)
        self.assertEqual(self.raw("GET", "/api/config", headers={"Host": "other.example.com:7780"})[0], 401)

    def test_forwarding_headers_ignored_on_main_port(self):
        with remote():
            for header in ("X-Forwarded-For", "CF-Connecting-IP", "X-Real-IP"):
                self.assertEqual(self.raw("GET", "/api/config", headers={header: "192.168.1.2"})[0], 401)

    def test_internal_is_not_for_a_sign_in_through_a_proxy_on_this_host(self):
        self.assertEqual(self.raw("GET", "/internal/channels/1")[0], 404)   # an engine: loopback, no sign-in; no channel 1
        self.app.users.add("Keith", "s3cret-pass")
        self.app.users.add("Sam", "s3cret-pass", "viewer")
        for name in ("Keith", "Sam"):
            headers = {"Cookie": "%s=%s" % (auth.COOKIE, self.app.sessions.create(self.app.users.id_of(name))),
                       "X-Forwarded-For": "203.0.113.9"}
            self.assertEqual(self.raw("GET", "/internal/channels/1", headers=headers)[0], 403, name)
        self.assertEqual(self.raw("GET", "/internal/channels/1")[0], 404)

    def test_tunnel_port_always_remote(self):
        port = self.start_tunnel()
        self.app.users.add("Keith", "s3cret-pass")
        self.assertEqual(self.raw("GET", "/api/config", port=port)[0], 401)
        _, _, _, cookie = self.login(port=port)
        self.assertEqual(self.raw("GET", "/api/config", port=port, headers={"Cookie": cookie})[0], 200)
        self.assertEqual(self.raw("GET", "/internal/channels/1", port=port, headers={"Cookie": cookie})[0], 403)
        self.login(password="wrong-pass", port=port, headers={"CF-Connecting-IP": "203.0.113.9"})
        self.login(password="wrong-pass", port=port, headers={"CF-Connecting-IP": "not an address"})
        failed = self.entries("login_failed")
        self.assertEqual((failed[1]["ip"], failed[1]["via"]), ("203.0.113.9", "tunnel"))
        self.assertEqual(failed[0]["ip"], "127.0.0.1")

    def test_cookie_flags(self):
        self.app.users.add("Keith", "s3cret-pass")
        with remote():
            res = self.login()[2]
        flags = res.getheader("Set-Cookie")
        self.assertIn("HttpOnly", flags)
        self.assertIn("SameSite=Lax", flags)
        self.assertNotIn("Secure", flags)
        with remote():   # the user's own HTTPS proxy in front of the main port
            self.assertIn("Secure", self.login(headers={"X-Forwarded-Proto": "https"})[2].getheader("Set-Cookie"))
        res = self.login(port=self.start_tunnel())[2]
        self.assertIn("Secure", res.getheader("Set-Cookie"))

    def test_rate_limit(self):
        self.app.users.add("Keith", "s3cret-pass")
        with remote():
            for _ in range(auth.FAIL_LIMIT):
                self.assertEqual(self.login(password="wrong-pass")[0], 401)
            self.assertEqual(self.login()[0], 429)

    def test_password_change_and_delete_end_sessions(self):
        self.app.users.add("Keith", "s3cret-pass")
        self.app.users.add("Sam", "other-pass")
        with remote():
            cookie = self.login()[3]
            sam = self.login("Sam", "other-pass")[3]
            self.assertEqual(self.raw("PUT", "/api/users/Keith", {"password": "new-password"},
                                      headers={"Cookie": sam})[0], 200)
            self.assertEqual(self.raw("GET", "/api/config", headers={"Cookie": cookie})[0], 401)
            self.assertEqual(self.raw("DELETE", "/api/users/Sam", headers={"Cookie": sam})[0], 200)
            self.assertEqual(self.raw("GET", "/api/config", headers={"Cookie": sam})[0], 401)

    def test_user_routes(self):
        self.assertEqual(self.raw("POST", "/api/users", {"name": "Keith", "password": "s3cret-pass"})[0], 200)
        listed = self.raw("GET", "/api/users")[1]
        self.assertEqual((listed["users"], listed["apps"]), (["Keith"], []))
        self.assertEqual([(u["name"], u["role"], u["app"], u["pin"]) for u in listed["accounts"]],
                         [("Keith", "admin", False, False)])
        self.assertNotIn("scrypt", json.dumps(listed))
        status, data, _ = self.raw("POST", "/api/users", {"name": "keith", "password": "s3cret-pass"})
        self.assertEqual(status, 400)
        self.assertIn("already", data["error"])
        self.assertEqual(self.raw("POST", "/api/users", {"name": "Sam", "password": "short"})[0], 400)
        self.assertEqual(self.raw("DELETE", "/api/users/nobody")[0], 404)

    def test_the_last_account_cannot_be_deleted_with_the_tunnel_on(self):
        # Deleting the only account while the tunnel is on would lock remote access out forever (403 on
        # every sign-in): refused until the tunnel is off or a second account exists. (RevEngine review)
        self.assertEqual(self.raw("POST", "/api/users", {"name": "Keith", "password": "s3cret-pass"})[0], 200)
        self.store.update(lambda c: c["tunnel"].update(mode="free"))
        status, data, _ = self.raw("DELETE", "/api/users/Keith")
        self.assertEqual(status, 400)
        self.assertIn("turn the tunnel off", data["error"])
        self.assertEqual(self.app.users.list(), ["Keith"])   # still there
        self.raw("POST", "/api/users", {"name": "Pat", "password": "other-pass"})
        self.assertEqual(self.app.users.role("Pat"), "viewer")   # no role given: the least, after the first account
        self.raw("POST", "/api/users", {"name": "Sam", "password": "other-pass", "role": "admin"})
        self.assertEqual(self.raw("DELETE", "/api/users/Keith")[0], 200)   # a second admin: allowed

    def test_change_audited_without_body(self):
        status, _, _ = self.raw("PUT", "/api/config?x=1", {"timezone": "America/New_York"})
        self.assertEqual(status, 200)
        entry = self.entries("change", 1)[0]
        self.assertEqual((entry["user"], entry["via"], entry["method"], entry["path"], entry["status"]),
                         ("local", "local", "PUT", "/api/config", 200))
        self.assertNotIn("America/New_York", json.dumps(entry))
        self.raw("PUT", "/api/providers/nope", {"name": "x"})
        self.assertEqual(self.entries("change", 2)[0]["status"], 404)

    def test_users_in_the_backup_but_never_in_config(self):
        self.app.users.add("Keith", "s3cret-pass")
        self.app.devices.create(self.app.users.id_of("Keith"), "Den TV", "tv", "viewer")
        self.assertNotIn("scrypt$", json.dumps(self.raw("GET", "/api/config")[1]))
        import io
        import tarfile
        from app import snapshots
        info = snapshots.create(self.store)
        with tarfile.open(fileobj=io.BytesIO(snapshots.read(self.store, info["name"]))) as tar:
            names = tar.getnames()
            text = b"".join(tar.extractfile(n).read() for n in names if tar.getmember(n).isfile())
        self.assertIn("users.json", names)
        self.assertNotIn("devices.json", names)
        self.assertNotIn("sessions.json", names)
        self.assertTrue(os.path.exists(os.path.join(self.store.data_dir, "server.json")))
        self.assertNotIn("server.json", names)

    def test_restore_signs_out_users_who_are_gone(self):
        self.app.users.add("Dana", "s3cret-pass")
        name = self.raw("POST", "/api/backups")[1]["name"]
        os.remove(self.app.users.path)
        old = self.app.users.default()["id"]
        _, device = self.app.devices.create(old, "Den TV", "tv", "viewer")
        session = self.app.sessions.create(old)
        store, threads, reown = self.app.recorders.store, [], main.reown_recordings
        os.makedirs(store.root, exist_ok=True)
        rec = store.create(old, {"uid": "c", "name": "C"}, "p", "s", 0, 1, "best")
        with mock.patch("app.main.reown_recordings", lambda *a: threads.append(reown(*a))):
            self.assertEqual(self.raw("POST", "/api/backups/%s/restore" % name)[0], 200)
        threads[0].join(30)
        self.assertEqual(store.get(rec["id"])["owner"], self.app.users.default()["id"])
        self.assertEqual(self.app.users.list(), ["Dana"])
        for devices, sessions in ((self.app.devices, self.app.sessions),
                                  (auth.Devices(self.store.data_dir), auth.Sessions(self.store.data_dir))):
            self.assertEqual(devices.lookup(device)["user"], self.app.users.default()["id"])   # a home device follows it
            self.assertIsNone(sessions.user_for(session))

    def test_restore_signs_out_ids_in_no_users_file(self):
        self.app.users.add("Dana", "s3cret-pass")
        name = self.raw("POST", "/api/backups")[1]["name"]
        os.remove(self.app.users.path)   # "remove it to start over" leaves the old accounts' devices behind
        _, device = self.app.devices.create("u_gone", "Den TV", "tv", "viewer")
        session = self.app.sessions.create("u_gone")
        self.assertEqual(self.raw("POST", "/api/backups/%s/restore" % name)[0], 200)
        for devices, sessions in ((self.app.devices, self.app.sessions),
                                  (auth.Devices(self.store.data_dir), auth.Sessions(self.store.data_dir))):
            self.assertIsNone(devices.lookup(device))
            self.assertIsNone(sessions.user_for(session))

    def test_audit_route(self):
        audit.record(self.store.data_dir, "login", "Keith", "203.0.113.9", "tunnel")
        status, data, _ = self.raw("GET", "/api/audit?limit=5")
        self.assertEqual(status, 200)
        self.assertEqual(data["entries"][0]["user"], "Keith")

    def test_watch_audited(self):
        done = threading.Event()
        done.set()
        watch = types.SimpleNamespace(pipe=types.SimpleNamespace(chunks=lambda: iter([b"x" * 10])),
                                      end=lambda *a: None, done=done, reason=None)
        self.app._watches = types.SimpleNamespace(play=lambda *a, **k: watch)
        with mock.patch.object(servermod.Handler, "_watch_target",
                               lambda self: ("r", "f", "t", "Raccoon Network HD")):
            status, _, _ = self.raw("GET", "/api/watch?row=1")
        self.assertEqual(status, 200)
        entry = self.entries("watch")[0]
        self.assertEqual((entry["user"], entry["channel"]), ("local", "Raccoon Network HD"))


class TvFolderTests(ApiTestCase):
    """/tv/ serves the folder tv of the data folder to anybody, and nothing else of the data folder."""
    raw, start_tunnel = AuthServerTests.raw, AuthServerTests.start_tunnel

    def setUp(self):
        super().setUp()
        self.tunnel = None
        self.addCleanup(lambda: self.tunnel and (self.tunnel.shutdown(), self.tunnel.server_close()))
        self.app.users.add("Sam", "s3cret-pass")
        self.folder = os.path.join(self.dir, "tv")
        self.put("users-copy.json", "SECRET")
        for name, text in (("index.html", "<p>page"), ("app/main.js", "main"), ("vendor/x.js", "x"), ("x.wasm", "\0asm"),
                           (".hidden", "SECRET"), (".git/config", "SECRET")):
            self.put("tv/" + name, text)

    def put(self, name, text):
        path = os.path.join(self.dir, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as handle:
            handle.write(text)

    def places(self):
        """Every way in without a sign-in: (name, port), each with its rules in force."""
        yield "home", self.port
        self.store.update(lambda cfg: cfg.update(access={"require_signin_at_home": True}))
        yield "home with sign-in", self.port
        with remote():
            yield "remote", self.port
        yield "tunnel", self.start_tunnel()

    def test_open_everywhere(self):
        for place, port in self.places():
            with self.subTest(place):
                status, body, res = self.raw("GET", "/tv?x=1", port=port)
                self.assertEqual((status, body, res.getheader("Location")), (302, b"", "/tv/"))
                self.assertEqual(self.raw("HEAD", "/tv", port=port)[0], 302)
                for path, body, kind in (("/tv/", b"<p>page", "text/html; charset=utf-8"),
                                         ("/tv/?x=1", b"<p>page", "text/html; charset=utf-8"),
                                         ("/tv/index.html", b"<p>page", "text/html; charset=utf-8"),
                                         ("/tv/app/main.js", b"main", "text/javascript; charset=utf-8"),
                                         ("/tv/x.wasm", b"\0asm", "application/wasm")):
                    status, got, res = self.raw("GET", path, port=port)
                    self.assertEqual((status, got, res.getheader("Content-Type")), (200, body, kind), path)
                    status, got, head = self.raw("HEAD", path, port=port)
                    self.assertEqual((status, got, head.getheader("Content-Length")), (200, b"", str(len(body))), path)
                self.assertEqual(self.raw("POST", "/tv/", {}, port=port)[0], 405)
                self.assertEqual(self.raw("POST", "/tv", {}, port=port)[0], 405)

    def test_the_headers_of_coaxs_own_pages(self):
        for path, frame in (("/tv/", "DENY"), ("/tv/app/main.js", None), ("/tv/vendor/x.js", None)):
            res = self.raw("GET", path)[2]
            tag = res.getheader("ETag")
            self.assertEqual((res.getheader("Cache-Control"), res.getheader("X-Content-Type-Options"),
                              res.getheader("X-Frame-Options")), ("no-cache", "nosniff", frame), path)
            status, body, again = self.raw("GET", path, headers={"If-None-Match": tag})
            self.assertEqual((status, body, again.getheader("ETag")), (304, b"", tag), path)
        self.assertEqual(self.raw("GET", "/vendor/fonts/InterVariable.woff2")[2].getheader("Cache-Control"), "public, max-age=604800")

    def test_nothing_but_the_folders_files(self):
        os.symlink(os.path.join(self.dir, "config.json"), os.path.join(self.folder, "link.json"))
        os.symlink(self.dir, os.path.join(self.folder, "up"))
        os.symlink("app/main.js", os.path.join(self.folder, "inside.js"))
        self.put("tv-old/x.txt", "SECRET")   # a name that begins like the folder's
        os.symlink("../tv-old", os.path.join(self.folder, "old"))
        os.mkfifo(os.path.join(self.folder, "pipe"))
        paths = ("/tv/../config.json", "/tv/%2e%2e/users.json", "/tv/..%2fusers.json", "/tv/%2e%2e%2fusers-copy.json",
                 "/tv/app/../../users-copy.json", "/tv/../index.html", "/tv/app/..", "/tv/..", "/tv/../tv/index.html",
                 "/tv/%252e%252e/users.json", "/tv/../api/config", "/tv/../login.html", "/tv//../users-copy.json",
                 "/tv/link.json", "/tv/up/users.json", "/tv/old/x.txt", "/tv/pipe", "/tv/app", "/tv/app/", "/tv/nope.js",
                 "/tv/.hidden", "/tv/%2ehidden", "/tv/.git/config", "/tv/index.html%00", "/tv/%00", "/tv/" + "a" * 300,
                 "/tv/" + self.dir + "/users.json", "/tv/%2f" + self.dir[1:] + "/users.json")
        for place, port in self.places():
            with self.subTest(place):
                for path in paths:
                    for method in ("GET", "HEAD"):
                        self.assertEqual(self.raw(method, path, port=port)[:2], (404, b"not found\n" if method == "GET" else b""), path)
                self.assertEqual(self.raw("GET", "/tv/inside.js", port=port)[1], b"main")

    def test_the_folder_is_no_link(self):
        """One to backups/ would give the backups to anybody."""
        self.put("backups/index.html", "SECRET")
        os.rename(self.folder, os.path.join(self.dir, "tv-2"))
        for target in ("tv-2", "backups", ".", self.dir, "/"):
            os.symlink(target, self.folder)
            for path in ("/tv", "/tv/", "/tv/index.html", "/tv/users-copy.json"):
                self.assertEqual(self.raw("GET", path)[0], 404, (target, path))
            os.remove(self.folder)

    def opened(self, fail=None, cut=None):
        """Every read of a served file lands in the list this gives. fail: open raises it. cut: the file ends there."""
        reads = []

        def fake(path, mode):
            if fail:
                raise fail
            handle = open(path, mode)
            real, left = handle.read, [cut]

            def read(size=-1):
                reads.append(size)
                data = real(size)
                if cut is not None:
                    data, left[0] = data[:left[0]], max(0, left[0] - len(data))
                return data
            opened = mock.MagicMock(wraps=handle, read=read)
            opened.__enter__.return_value = opened
            opened.__exit__.side_effect = lambda *_: handle.close()
            return opened
        patch = mock.patch.object(servermod, "open", fake, create=True)
        patch.start()
        self.addCleanup(patch.stop)
        return reads

    def test_a_file_is_never_held_whole(self):
        text = "0123456789" * 60000
        self.put("tv/big.wasm", text)
        reads = self.opened()
        for path in ("/tv/big.wasm", "/app.css"):
            tag = self.raw("HEAD", path)[2].getheader("ETag")
            self.assertEqual(self.raw("GET", path, headers={"If-None-Match": tag})[0], 304)
            self.assertEqual(reads, [], path)
        status, body, res = self.raw("GET", "/tv/big.wasm")
        self.assertEqual((status, body, res.getheader("Content-Length")), (200, text.encode(), "600000"))
        self.assertGreater(len(reads), 2)
        self.assertTrue(all(0 < size <= 256 * 1024 for size in reads), reads)

    def test_a_file_cut_short_while_it_is_sent_ends_the_connection(self):
        self.put("tv/big.wasm", "x" * 600000)
        self.opened(cut=300000)
        with self.assertNoLogs("coax", "ERROR"), self.assertRaises(http.client.IncompleteRead) as caught:
            self.raw("GET", "/tv/big.wasm")
        self.assertEqual(len(caught.exception.partial), 300000)

    def test_a_file_that_cannot_be_opened_is_not_found(self):
        for error in (PermissionError("no"), FileNotFoundError("gone")):
            self.opened(fail=error)
            with self.assertNoLogs("coax", "ERROR"):
                for method in ("GET", "HEAD"):
                    for path in ("/tv/", "/tv/app/main.js", "/app.css"):
                        self.assertEqual(self.raw(method, path)[0], 404, path)

    def test_without_the_folder(self):
        os.rename(self.folder, os.path.join(self.dir, "gone"))
        for place, port in self.places():
            for path in ("/tv", "/tv/", "/tv/index.html"):
                self.assertEqual(self.raw("GET", path, port=port)[0], 404, (place, path))

    def test_every_other_address_answers_as_before(self):
        self.assertEqual(self.raw("GET", "/brand/../index.html")[0], 200)
        with remote():
            for path in ("/tvx", "/tv.html", "/TV/", "/x/../tv/", "/%74v/", "/brand/"):
                self.assertEqual(self.raw("GET", path)[0], 302, path)
                self.assertIn("/login.html?next=", self.raw("GET", path)[2].getheader("Location"))
            self.assertEqual(self.raw("GET", "/api/config")[0], 401)
            self.assertEqual(self.raw("GET", "/brand/../tv/index.html")[0], 404)   # looked for among coax's own files


class ReviewFixTests(AuthServerTests):
    def test_static_prefix_cannot_climb_out(self):
        with remote():
            for path in ("/brand/../index.html", "/brand/%2e%2e/pages/settings.js", "/vendor/fonts/../../api.js"):
                self.assertIn(self.raw("GET", path)[0], (302, 401), path)

    def test_padded_name_still_ends_sessions(self):
        self.app.users.add("Keith", "s3cret-pass")
        with remote():
            cookie = self.login()[3]
        self.assertEqual(self.raw("PUT", "/api/users/%20Keith", {"password": "new-password"})[0], 200)
        with remote():
            self.assertEqual(self.raw("GET", "/api/config", headers={"Cookie": cookie})[0], 401)

    def test_session_of_missing_account_refused(self):
        token = self.app.sessions.create("Ghost")
        with remote():
            self.assertEqual(self.raw("GET", "/api/config", headers={"Cookie": "coax_session=" + token})[0], 401)

    def test_ipv6_rotation_is_one_client(self):
        port = self.start_tunnel()
        self.app.users.add("Keith", "s3cret-pass")
        for i in range(auth.FAIL_LIMIT):
            self.login(password="wrong-pass", port=port, headers={"CF-Connecting-IP": "2001:db8:1:2::%x" % (i + 1)})
        status = self.login(port=port, headers={"CF-Connecting-IP": "2001:db8:1:2:ffff::1"})[0]
        self.assertEqual(status, 429)


class SecondReviewTests(AuthServerTests):
    def test_session_survives_an_odd_cookie_before_it(self):
        self.app.users.add("Keith", "s3cret-pass")
        with remote():
            cookie = self.login()[3]
            for before in ('pref={"necessary":true}', "x=a b", 'q="open'):
                status, data, _ = self.raw("GET", "/api/auth/me", headers={"Cookie": "%s; %s" % (before, cookie)})
                self.assertEqual(data["user"], "Keith", before)

    def test_me_refreshes_the_cookie(self):
        self.app.users.add("Keith", "s3cret-pass")
        with remote():
            cookie = self.login()[3]
            _, _, res = self.raw("GET", "/api/auth/me", headers={"Cookie": cookie})
        refreshed = res.getheader("Set-Cookie") or ""
        self.assertTrue(refreshed.startswith(cookie + ";"), refreshed)
        self.assertIn("Max-Age=%d" % (auth.SESSION_DAYS * 86400), refreshed)
        self.assertIn("HttpOnly", refreshed)
        self.assertIsNone(self.raw("GET", "/api/auth/me")[2].getheader("Set-Cookie"))   # local: no cookie

    def test_password_change_during_sign_in_leaves_no_session(self):
        self.app.users.add("Keith", "s3cret-pass")
        real = auth.verify_password

        def slow_check(password, stored):   # the password changes while the old one is being checked
            ok = real(password, stored)
            if password == "s3cret-pass":
                self.app.users.update("Keith", password="brand-new-pass")
                self.app.sessions.end_user(self.app.users.id_of("Keith"))
            return ok
        with remote(), mock.patch.object(auth, "verify_password", slow_check):
            status, _, _, cookie = self.login()
        self.assertEqual(status, 401)
        self.assertEqual(self.app.sessions.items, {})

    def test_main_port_cannot_be_the_tunnel_port(self):
        status, data, _ = self.raw("PUT", "/api/config", {"server": {"port": servermod.TUNNEL_PORT,
                                                                     "base_url": "http://127.0.0.1:7780"}})
        self.assertEqual(status, 400, data)
        self.assertIn("7781", data["error"])

    def test_longest_unicode_name_can_be_managed(self):
        name = "\u754c" * 64   # Users.add allows 64 characters; encoded in the URL that is 576
        self.app.users.add(name, "s3cret-pass")
        path = "/api/users/" + urllib.parse.quote(name)
        self.assertEqual(self.raw("PUT", path, {"password": "new-password"})[0], 200)
        self.assertEqual(self.raw("DELETE", path)[0], 200)
        self.assertEqual(self.app.users.list(), [])

    def test_the_last_account_goes_and_everyone_is_signed_out(self):
        self.app.users.add("Keith", "s3cret-pass")
        self.app.users.add("Sam", "other-pass", "viewer")
        self.store.update(lambda c: c["access"].update(require_signin_at_home=True))
        cookie = {"Cookie": self.login()[3]}
        device = {"Authorization": "Bearer " + self.app.devices.create(self.app.users.id_of("Keith"), "Den TV", "tv", "admin")[1]}
        status, data, _ = self.raw("DELETE", "/api/users/Keith", headers=cookie)
        self.assertEqual((status, "only admin" in data["error"]), (400, True))   # Sam could not manage coax
        self.assertEqual(self.raw("GET", "/api/config", headers=device)[0], 200)
        for name in ("Sam", "Keith"):
            self.assertEqual(self.raw("DELETE", "/api/users/" + name, headers=cookie)[0], 200)
        self.assertEqual((self.app.sessions.items, self.app.devices.list()), ({}, []))
        self.assertEqual(self.raw("GET", "/client/v1/me", headers=device)[0], 401)
        self.assertEqual(self.raw("GET", "/api/config")[0], 200)   # no accounts: home is open, whatever the switch says
        with remote():
            for headers in ({}, cookie, device):
                self.assertEqual(self.raw("GET", "/api/config", headers=headers)[0], 401)
        self.assertEqual(self.raw("POST", "/api/users", {"name": "Keith", "password": "s3cret-pass"})[0], 200)
        self.assertEqual(self.raw("GET", "/api/config", headers=device)[0], 401)   # the new Keith gets none of the old's

    def test_sign_out_from_home_ends_the_session(self):
        self.app.users.add("Keith", "s3cret-pass")
        with remote():
            _, _, _, cookie = self.login()
        self.assertEqual(self.raw("POST", "/api/auth/logout", headers={"Cookie": cookie})[0], 200)   # now local
        self.assertEqual(self.app.sessions.items, {})

    def test_a_stored_tunnel_port_still_starts(self):
        cfg = configmod.default_config()   # refused on save only: a config already on 7781 must not keep coax down
        cfg["server"].update(port=servermod.TUNNEL_PORT, base_url="http://127.0.0.1:7781")
        configmod.validate(cfg)

    def test_failed_sign_in_never_records_unknown_names(self):
        self.app.users.add("Keith", "s3cret-pass")
        with remote():
            self.login(name="my-actual-password")
            self.login(name="Keith", password="wrong-pass")
        rows = self.entries("login_failed", 2)
        self.assertEqual(sorted(r.get("name") for r in rows), ["(unknown)", "Keith"])
        self.assertNotIn("my-actual-password", json.dumps(rows))


if __name__ == "__main__":
    unittest.main()
