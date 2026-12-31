"""The README embeds the compose files and the .env examples verbatim in collapsed blocks; they must match the files."""
import os
import re
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BLOCK = re.compile(r"<summary><code>([^<]+)</code></summary>\n\n```[a-z]*\n(.*?)```\n", re.S)


def embeds(readme):
    """(file, embedded text) per collapsed block. A `.env` block belongs to the compose file shown just before it."""
    out, last = [], None
    for m in BLOCK.finditer(readme):
        name = m.group(1)
        if name == ".env":
            name = {"docker-compose.vpn.yml": ".env.vpn.example",
                    "docker-compose.endpoints.yml": ".env.endpoints.example"}.get(last, ".env.example")
        last = name
        out.append((name, m.group(2)))
    return out


class ReadmeEmbedsTest(unittest.TestCase):
    def test_embeds_match_files(self):
        with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as fh:
            found = embeds(fh.read())
        self.assertEqual(sorted(n for n, _ in found),
                         sorted(["docker-compose.yml", ".env.example", "docker-compose.vpn.yml", ".env.vpn.example",
                                 "docker-compose.endpoints.yml", ".env.endpoints.example",
                                 "docker-compose.discovery.yml", "docker-compose.vpn-discovery.yml"]))
        for name, text in found:
            with open(os.path.join(ROOT, name), encoding="utf-8") as fh:
                self.assertEqual(text, fh.read(), "README embed of %s differs from the file" % name)

    def test_plex_off_by_default_without_profiles(self):
        for name in ("docker-compose.yml", "docker-compose.vpn.yml"):
            with open(os.path.join(ROOT, name), encoding="utf-8") as fh:
                text = fh.read()
            plex = text[text.index("  coax-plex:"):]
            plex = plex[:plex.index("restart:")]
            self.assertIn("replicas: ${PLEX:-0}", plex, name)
            self.assertNotIn("profiles:", text, name)
            self.assertNotIn("network_mode", plex, name)
            self.assertIn("ALLOWED_NETWORKS=10.0.0.0/8,172.16.0.0/12,192.168.0.0/16", plex, name)
        with open(os.path.join(ROOT, "docker-compose.vpn.yml"), encoding="utf-8") as fh:
            vpn = fh.read()
        self.assertIn("FIREWALL_INPUT_PORTS=7780,7782,${PLEX_PORT:-32499},65001", vpn)
        self.assertRegex(vpn, r"\$\{PLEX_PORT:-32499\}:\$\{PLEX_PORT:-32499\} #.*LAN traffic from the Plex apps, not VPN traffic")


if __name__ == "__main__":
    unittest.main()
