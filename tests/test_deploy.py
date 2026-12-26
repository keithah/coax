"""The container's health check and entrypoint."""
import http.server
import json
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest import mock

from app import healthcheck

ROOT = os.path.join(os.path.dirname(__file__), "..")


class HealthcheckTests(unittest.TestCase):
    def test_the_health_check_asks_the_port_set_in_settings(self):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200 if self.path == "/healthz" else 404)
                self.end_headers()

            def log_message(self, *args):
                pass
        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w") as f:
                json.dump({"server": {"port": server.server_address[1]}}, f)
            self.assertEqual(healthcheck.port(path), server.server_address[1])
            with mock.patch.object(healthcheck.port, "__defaults__", (path,)):
                self.assertEqual(healthcheck.main(), 0)
            self.assertEqual(healthcheck.port(os.path.join(tmp, "missing.json")), 7780)   # first start: no config yet
            for bad in ("{", json.dumps({"server": {"port": "x"}}), json.dumps({"server": {"port": 0}})):
                with open(path, "w") as f:
                    f.write(bad)
                self.assertEqual(healthcheck.port(path), 7780)


    def test_the_dockerfile_uses_it(self):
        with open(os.path.join(ROOT, "Dockerfile")) as f:
            self.assertIn('CMD ["python", "-m", "app.healthcheck"]', f.read())


class SettingsReferenceTests(unittest.TestCase):
    def test_the_jellyfin_and_emby_rows_match_their_cards(self):
        # The Settings reference starts each row with its section (General, VOD...), then the setting: key a row by
        # either cell, so the lookup by setting name works with or without the Section column.
        rows = {}
        with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as f:
            for line in f:
                if line.startswith("| "):
                    for cell in line.split("|")[1:3]:
                        rows.setdefault(cell.strip(), line)
        for words in ("Connect to Jellyfin", "Quick Connect", "Disconnect", "Check folder", "Sync now"):
            self.assertIn(words, rows["Jellyfin"])
        self.assertNotIn("both required", rows["Jellyfin"])   # Quick Connect needs no API key
        for words in ("Emby URL", "API key", "`/emby`", "`/media/coax`", "Check folder", "Sync now"):
            self.assertIn(words, rows["Emby"])


@unittest.skipUnless(shutil.which("sh"), "no sh")
class EntrypointTests(unittest.TestCase):
    def run_entrypoint(self, jellyfin_files, emby_owner):
        """The entrypoint as root, with /jellyfin, /emby and /recordings pointed at temporary folders and the system tools it
        changes things with recorded instead of run."""
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        bin_, jf, em, rec, log = (os.path.join(tmp, x) for x in ("bin", "jellyfin", "emby", "recordings", "log"))
        for d in (bin_, jf, em, rec, os.path.join(tmp, "data")):
            os.mkdir(d)
        for name in jellyfin_files:
            open(os.path.join(jf, name), "w").close()
        tools = {
            "id": 'case "$1" in -u) echo 0;; -G) [ -n "${2:-}" ] && echo 1000 || echo 0;; esac',
            # /emby's owner as the test says, everything else owned by root; groups 5001 (/jellyfin), 5002 (/emby), 5003 (/recordings)
            "stat": 'case "$2" in %%u) [ "$3" = "%s" ] && echo %s || echo 0;; %%g) case "$3" in %s) echo 5001;; '
                    '%s) echo 5002;; %s) echo 5003;; *) echo 4321;; esac;; esac' % (em, emby_owner, jf, em, rec),
            "chown": 'echo "chown $*" >> "%s"' % log,
            "setpriv": 'echo "setpriv $*" >> "%s"' % log,
        }
        for name, body in tools.items():
            with open(os.path.join(bin_, name), "w") as f:
                f.write("#!/bin/sh\n" + body + "\n")
            os.chmod(os.path.join(bin_, name), 0o755)
        with open(os.path.join(ROOT, "docker-entrypoint.sh")) as f:
            script = f.read()
        script = (script.replace("DATA=/data", "DATA=%s/data" % tmp)
                  .replace("/jellyfin /emby /recordings", "%s %s %s" % (jf, em, rec)))
        path = os.path.join(tmp, "entrypoint.sh")
        with open(path, "w") as f:
            f.write(script)
        env = dict(os.environ, PATH=bin_ + os.pathsep + os.environ.get("PATH", ""))
        subprocess.run(["sh", path, "true"], env=env, check=True, capture_output=True, timeout=30)
        with open(log) as f:
            return f.read(), jf, em, rec

    def test_an_empty_folder_docker_made_for_an_optional_mount_is_given_to_coax(self):
        out, jf, em, rec = self.run_entrypoint([], "0")
        self.assertIn("chown 1000:1000 %s\n" % rec, out)
        self.assertIn("chown 1000:1000 %s\n" % jf, out)
        self.assertIn("chown 1000:1000 %s\n" % em, out)
        self.assertRegex(out, r"--groups=1000,(4321,)?5001,5002,5003 ")

    def test_a_shared_folder_in_use_is_never_re_owned_but_its_group_is_kept(self):
        out, jf, em, _ = self.run_entrypoint(["Movies"], "1001")   # Jellyfin's has files, Emby's is someone's
        self.assertNotIn(jf, out)
        self.assertNotIn(em, out)
        self.assertRegex(out, r"--groups=1000,(4321,)?5001,5002,5003 ")


if __name__ == "__main__":
    unittest.main()
