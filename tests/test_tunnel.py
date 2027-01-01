"""The built-in Cloudflare Tunnel supervisor, against a fake cloudflared script."""
import json
import os
import shutil
import stat
import sys
import tempfile
import time
import unittest
from unittest import mock

from app import tunnel as tunnelmod

FAKE = """#!%s
import json, os, subprocess, sys, time
out = os.environ["FAKE_OUT"]
child = subprocess.Popen(["sleep", "60"])          # a grandchild, to prove the whole group is stopped
with open(out, "a") as fh:
    fh.write(json.dumps({"argv": sys.argv[1:], "token": os.environ.get("TUNNEL_TOKEN"), "pid": os.getpid(),
                         "child": child.pid, "home": os.environ.get("HOME")}) + "\\n")
sys.stderr.write("2026-12-08T00:00:00Z INF |  https://quiet-fox-runs.trycloudflare.com  |\\n")
sys.stderr.write("2026-12-08T00:00:01Z INF Registered tunnel connection connIndex=0\\n")
sys.stderr.flush()
if os.environ.get("FAKE_EXIT"):
    sys.exit(1)
time.sleep(60)
"""


class FakeStore:
    def __init__(self, tunnel):
        self.cfg = {"tunnel": dict({"mode": "off", "api_token": "", "hostname": "", "tunnel_token": ""}, **tunnel)}
        self.listeners = []

    def get(self):
        return self.cfg


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:   # a zombie still answers kill(0); it is dead for our purpose
        with open("/proc/%d/stat" % pid) as fh:
            return fh.read().split()[2] != "Z"
    except OSError:
        import subprocess
        state = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
        return bool(state) and not state.startswith("Z")


class TunnelTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.out = os.path.join(self.dir, "runs.jsonl")
        self.binary = os.path.join(self.dir, "cloudflared")
        with open(self.binary, "w") as fh:
            fh.write(FAKE % sys.executable)
        os.chmod(self.binary, os.stat(self.binary).st_mode | stat.S_IXUSR)
        self.env = mock.patch.dict(os.environ, {"FAKE_OUT": self.out})
        self.env.start()
        self.t = None

    def tearDown(self):
        if self.t:
            self.t.stop()
        self.env.stop()
        shutil.rmtree(self.dir)

    def runs(self):
        try:
            with open(self.out) as fh:
                return [json.loads(line) for line in fh if line.strip()]
        except FileNotFoundError:
            return []

    def wait(self, check, timeout=10):
        end = time.time() + timeout
        while time.time() < end:
            if check():
                return True
            time.sleep(0.05)
        return False

    def start(self, **tunnel):
        self.t = tunnelmod.Tunnel(FakeStore(tunnel), binary=self.binary)
        self.t.apply()
        return self.t

    def test_free_reads_address_and_connects(self):
        connected = mock.Mock()
        self.t = t = tunnelmod.Tunnel(FakeStore({"mode": "free"}), binary=self.binary, on_connected=connected)
        t.apply()
        self.assertTrue(self.wait(lambda: connected.called))
        self.assertTrue(self.wait(lambda: t.status()["state"] == "connected"), t.status())
        self.assertEqual(t.status()["url"], "https://quiet-fox-runs.trycloudflare.com")
        run = self.runs()[0]
        self.assertEqual(run["argv"], ["tunnel", "--no-autoupdate", "--url", "http://127.0.0.1:7781"])
        self.assertIsNone(run["token"])
        self.assertNotEqual(run["home"], os.environ.get("HOME"))   # never reads a user's ~/.cloudflared

    def test_stop_kills_whole_group(self):
        t = self.start(mode="free")
        self.assertTrue(self.wait(lambda: t.status()["state"] == "connected"))
        run = self.runs()[0]
        t.stop()
        self.assertTrue(self.wait(lambda: not alive(run["pid"]) and not alive(run["child"])))
        self.assertEqual(t.status()["state"], "off")

    def test_restarts_after_exit_with_backoff(self):
        with mock.patch.dict(os.environ, {"FAKE_EXIT": "1"}), mock.patch.object(tunnelmod, "BACKOFF_FIRST", 0.2):
            t = self.start(mode="free")
            self.assertTrue(self.wait(lambda: len(self.runs()) >= 2), self.runs())
            self.assertEqual(t.status()["mode"], "free")
            self.assertTrue(self.wait(lambda: "connIndex" in t.status()["error"]), t.status())   # its last words

    def test_account_token_in_env_not_argv(self):
        t = self.start(mode="account", hostname="coax.example.com", tunnel_token="tok-secret-123")
        self.assertTrue(self.wait(lambda: t.status()["state"] == "connected"))
        run = self.runs()[0]
        self.assertEqual(run["token"], "tok-secret-123")
        self.assertNotIn("tok-secret-123", " ".join(run["argv"]))
        self.assertEqual(run["argv"], ["tunnel", "--no-autoupdate", "run"])
        self.assertEqual(t.status()["url"], "https://coax.example.com")

    def test_account_without_connect_does_not_start(self):
        t = self.start(mode="account", hostname="coax.example.com")
        time.sleep(0.3)
        self.assertEqual(self.runs(), [])
        self.assertEqual(t.status()["state"], "not connected")

    def test_mode_switch_stops_old_process_first(self):
        t = self.start(mode="free")
        self.assertTrue(self.wait(lambda: t.status()["state"] == "connected"))
        first = self.runs()[0]
        t.store.cfg["tunnel"].update(mode="account", hostname="coax.example.com", tunnel_token="tok-secret-123")
        t.on_config({}, t.store.cfg)
        self.assertFalse(alive(first["pid"]))   # gone before apply returns
        self.assertTrue(self.wait(lambda: len(self.runs()) == 2))
        self.assertEqual(self.runs()[1]["token"], "tok-secret-123")

    def test_status_during_replacement_never_uses_the_old_connection(self):
        t = self.start(mode="free")
        kill = t._kill
        for mode, host in (("account", "first.example.org"), ("account", "next.example.org"), ("free", "")):
            with self.subTest(mode=mode, host=host):
                self.assertTrue(self.wait(lambda: t.status()["state"] == "connected"))
                old = dict(t.store.cfg["tunnel"])
                t.store.cfg["tunnel"] = dict(mode=mode, hostname=host, tunnel_token="token" if host else "")

                def check_status():
                    self.assertEqual(t.status(), dict(mode=mode, hostname=host, state="starting", url="", error=""))

                def stopping(proc):
                    kill(proc)
                    check_status()

                check_status()  # config saved, listener not called yet
                with mock.patch.object(t, "_kill", stopping):
                    t.on_config({"tunnel": old}, t.store.cfg)
        self.assertTrue(self.wait(lambda: t.status()["state"] == "connected"))

    def test_api_token_change_does_not_restart(self):
        t = self.start(mode="account", hostname="coax.example.com", tunnel_token="tok-secret-123")
        self.assertTrue(self.wait(lambda: t.status()["state"] == "connected"))
        old = dict(t.store.cfg["tunnel"])
        t.store.cfg["tunnel"] = dict(old, api_token="new-api-token")
        t.on_config({"tunnel": old}, t.store.cfg)
        time.sleep(0.3)
        self.assertEqual(len(self.runs()), 1)

    def test_api_address_is_not_the_tunnel(self):
        self.assertIsNone(tunnelmod.URL_RE.search('failed to request quick Tunnel: Post "https://api.trycloudflare.com/tunnel"'))
        self.assertTrue(tunnelmod.URL_RE.search("|  https://quiet-fox-runs.trycloudflare.com  |"))

    def test_no_start_after_stop(self):
        t = self.start(mode="off")
        t.stop()
        t.store.cfg["tunnel"]["mode"] = "free"
        t.apply()
        time.sleep(0.3)
        self.assertEqual(self.runs(), [])

    def test_status_does_not_wait_for_a_stop(self):
        t = self.start(mode="off")
        with t._lock:   # as while apply() kills an old cloudflared
            out = []
            th = __import__("threading").Thread(target=lambda: out.append(t.status()))
            th.start()
            th.join(1)
            self.assertEqual(len(out), 1)

    def test_missing_binary_is_one_error(self):
        with self.assertLogs("coax.tunnel", "ERROR") as logs:
            self.t = tunnelmod.Tunnel(FakeStore({"mode": "free"}), binary=os.path.join(self.dir, "nope"))
            self.t.apply()
            self.assertTrue(self.wait(lambda: self.t.status()["state"] == "error"))
            time.sleep(0.3)
        self.assertEqual(len(logs.records), 1)
        self.assertIn("cloudflared", self.t.status()["error"])


from tests.test_server_api import ApiTestCase  # noqa: E402
from app import config as configmod  # noqa: E402


class TunnelApiTests(ApiTestCase):
    def saved(self):
        return self.store.get()["tunnel"]

    def test_cannot_switch_on_without_accounts(self):
        status, data, _ = self.request("PUT", "/api/tunnel", {"mode": "free"})
        self.assertEqual(status, 400, data)
        self.assertIn("account", data["error"])
        self.assertEqual(self.saved()["mode"], "off")

    def test_free_saved_and_off_always_allowed(self):
        self.app.users.add("helper", "longpassword")
        status, data, _ = self.request("PUT", "/api/tunnel", {"mode": "free"})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.saved()["mode"], "free")
        self.assertEqual(data["mode"], "free")
        self.app.users.delete("helper")
        self.assertEqual(self.request("PUT", "/api/tunnel", {"mode": "off"})[0], 200)

    def test_secrets_masked_and_mask_keeps_saved(self):
        self.app.users.add("helper", "longpassword")
        self.store.update(lambda c: c["tunnel"].update(mode="account", hostname="coax.example.com",
                                                       api_token="api-secret-1", tunnel_token="tun-secret-1",
                                                       tunnel_id="abc"))
        for path in ("/api/tunnel", "/api/config"):
            status, data, response = self.request("GET", path)
            text = json.dumps(data)
            self.assertNotIn("api-secret-1", text, path)
            self.assertNotIn("tun-secret-1", text, path)
        status, data, _ = self.request("GET", "/api/tunnel")
        self.assertEqual(data["api_token"], configmod.MASK)
        status, data, _ = self.request("PUT", "/api/tunnel", {"mode": "account", "api_token": configmod.MASK,
                                                              "hostname": "coax.example.com"})
        self.assertEqual(status, 200, data)
        self.assertEqual(self.saved()["api_token"], "api-secret-1")
        self.assertEqual(self.saved()["tunnel_token"], "tun-secret-1")

    def test_config_put_never_touches_tunnel(self):
        self.store.update(lambda c: c["tunnel"].update(mode="free", api_token="api-secret-1"))
        body = {"autosave_minutes": 3, "tunnel": {"mode": "off", "api_token": "x"}}
        self.assertEqual(self.request("PUT", "/api/config", body)[0], 200)
        self.assertEqual(self.saved()["mode"], "free")
        self.assertEqual(self.saved()["api_token"], "api-secret-1")

    def test_new_hostname_clears_what_connect_stored(self):
        self.app.users.add("helper", "longpassword")
        self.store.update(lambda c: c["tunnel"].update(mode="account", hostname="coax.example.com",
                                                       api_token="api-secret-1", account_id="acc", zone_id="z",
                                                       tunnel_id="t", tunnel_token="tun-secret-1",
                                                       dns_record_id="r"))
        status, data, _ = self.request("PUT", "/api/tunnel", {"mode": "account", "api_token": configmod.MASK,
                                                              "hostname": "tv.example.org"})
        self.assertEqual(status, 200, data)
        saved = self.saved()
        self.assertEqual(saved["hostname"], "tv.example.org")
        for key in ("account_id", "zone_id", "tunnel_id", "tunnel_token", "dns_record_id"):
            self.assertEqual(saved[key], "", key)
        self.assertEqual(saved["api_token"], "api-secret-1")

    def test_bad_values_refused(self):
        self.app.users.add("helper", "longpassword")
        for body in ({"mode": "on"}, {"mode": "account", "hostname": "not a host"},
                     {"mode": "account", "hostname": "https://coax.example.com/"}):
            self.assertEqual(self.request("PUT", "/api/tunnel", body)[0], 400, body)

    def test_restore_never_touches_tunnel(self):
        self.store.update(lambda c: c["tunnel"].update(mode="account", hostname="coax.example.com",
                                                       tunnel_token="tun-secret-1", tunnel_id="t"))
        old = configmod.default_config()
        old.pop("tunnel")   # a backup from before the tunnel
        old["server"]["base_url"] = "http://127.0.0.1:7780"
        self.store.replace(old)
        self.assertEqual((self.saved()["mode"], self.saved()["tunnel_token"]), ("account", "tun-secret-1"))

    def test_status_without_port_says_why(self):
        self.app.users.add("helper", "longpassword")
        self.store.update(lambda c: c["tunnel"].update(mode="free"))
        self.app.tunnel = None   # main could not open 7781, so it never started cloudflared
        data = self.request("GET", "/api/tunnel")[1]
        self.assertEqual(data["state"], "error")
        self.assertIn("7781", data["error"])

    def test_tunnel_secrets_redacted_from_logs(self):
        from app import hub
        cfg = configmod.default_config()
        cfg["tunnel"].update(api_token="api-secret-1", tunnel_token="tun-secret-1")
        hub._learn_secrets(cfg)
        self.assertEqual(hub._redact("x api-secret-1 tun-secret-1 y"), "x ******** ******** y")


if __name__ == "__main__":
    unittest.main()
