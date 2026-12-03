"""Small page behaviors, run in Node on the page's own source with the rest stubbed (skipped without Node)."""
import json
import os
import re
import shutil
import subprocess
import unittest

PAGES = os.path.join(os.path.dirname(__file__), "..", "app", "web", "pages")
NODE = shutil.which("node") or ("/usr/local/bin/node" if os.path.exists("/usr/local/bin/node") else None)


def source(page):
    with open(os.path.join(PAGES, page), encoding="utf-8") as f:
        return f.read()


def run(script):
    out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


@unittest.skipUnless(NODE, "node is not installed")
class UiPageTests(unittest.TestCase):
    def test_a_plex_conversion_card_says_converting_not_original_format(self):
        fn = re.search(r"^function vodCardInner\(.*?^}\n", source("status.js"), re.S | re.M).group(0)
        stubs = ("const history = new Map(); const esc = (s) => String(s); const icon = () => '';"
                 "const spark = () => ''; const fmtRate = () => ''; const fmtDuration = () => '';"
                 "const fmtBytes = () => ''; const stopVodButton = () => '';")
        play = {"name": "A", "kind": "movie", "client_ip": "192.168.1.9", "provider_id": "p1", "sent": 0}
        got = run(stubs + fn + "console.log(JSON.stringify([vodCardInner(%s, 'k'), vodCardInner(%s, 'k')]))"
                  % (json.dumps(dict(play, converting=True)), json.dumps(play)))
        self.assertIn("Converting", got[0])
        vaapi = run(stubs + fn + "console.log(JSON.stringify(vodCardInner(%s, 'k')))"
                    % json.dumps(dict(play, converting=True, encoder="VAAPI")))
        self.assertIn("Converting · VAAPI", vaapi)
        self.assertNotIn("Original format", got[0])
        self.assertIn("Original format", got[1])
        self.assertNotIn("Converting", got[1])

    def test_the_second_switches_follow_convert(self):
        block = re.search(r"\} else if \(t\.dataset\.plx\) \{\n(.*?)\n    \} else if", source("settings.js"), re.S).group(1)
        script = """
const heavy = { hidden: true };
const old = { hidden: true };
const card = { querySelector: (sel) => ({
  '[data-plx="convert_heavy"]': { closest: (c) => (c === ".switch" ? heavy : null) },
  '[data-plx="convert_old_formats"]': { closest: (c) => (c === ".switch" ? old : null) } }[sel]) };
const draft = { plex: {} };
const seen = [];
for (const checked of [true, false]) {
  const t = { dataset: { plx: "convert" }, checked, closest: (c) => (c === ".card" ? card : null) };
  %s
  seen.push(heavy.hidden, old.hidden);
}
console.log(JSON.stringify(seen));""" % block
        self.assertEqual(run(script), [False, False, True, True])

    def test_bulk_add_warning_counts_channels_when_it_is_the_only_destination_shown(self):
        line = re.search(r"^\s*const toChannels = .*;$", source("ondemand.js"), re.M).group(0)
        script = """
const S = { dests: { channels: false, plex: true } };   // Plex was switched off elsewhere: only Channels DVR shown
const dests = () => ["channels"];
const addsTo = () => ["channels"];
const vals = [1, 2, 3];
%s
console.log(JSON.stringify(toChannels));""" % line
        self.assertEqual(run(script), 3)

    def test_an_empty_measure_interval_saves_the_default(self):
        # Clearing "Measure every (minutes)" must save the server's default, not a far shorter interval that logs in
        # to every panel from every exit many times more often.
        from app import egress
        line = re.search(r"^\s*interval_minutes: (Number\(d\.egress\.interval_minutes\) \|\| \d+),$",
                         source("settings.js"), re.M).group(1)
        got = run("const d = { egress: { interval_minutes: '' } }; console.log(JSON.stringify(%s));" % line)
        self.assertEqual(got, egress.default_settings()["interval_minutes"])

    # ---- FastChannels (Providers page and stream warnings)
    PROVIDER_STUBS = ("const esc = (s) => String(s); const icon = () => ''; const fmtInt = String; const fmtAgo = () => 'now';"
                      "const switchHtml = () => ''; const redact = (u) => u;")

    def provider_card(self, provider):
        fn = re.search(r"^function cardHtml\(.*?^}\n", source("providers.js"), re.S | re.M).group(0)
        return run(self.PROVIDER_STUBS + fn + "console.log(JSON.stringify(cardHtml(%s)))" % json.dumps(provider))

    def fc_provider(self, **extra):
        return dict({"id": "p9", "name": "FastChannels", "type": "fastchannels", "server": "http://fc:5523", "format": "hls",
                     "enabled": True, "lines": [{"id": "l1", "max_streams": 0}], "groups": [], "refresh_hours": 24,
                     "catalog": {"fetched_at": 1, "streams": 3, "groups": 1}, "refresh": {}}, **extra)

    def test_fc_card_badge_and_sync_line(self):
        html = self.provider_card(self.fc_provider(fc_sync={"at": 1, "error": "", "enabled": 2, "disabled": 0, "owned": 7}))
        self.assertIn(">FastChannels</span>", html)
        self.assertNotIn(">Xtream</span>", html)
        self.assertIn("7 channels turned on in FastChannels", html)

    def test_fc_card_shows_the_sync_error_as_a_warning(self):
        html = self.provider_card(self.fc_provider(fc_sync={"at": 1, "error": "FastChannels answered 503", "enabled": 0,
                                                            "disabled": 0, "owned": 7}))
        self.assertIn("FastChannels answered 503", html)
        self.assertNotIn("turned on in FastChannels", html)
        self.assertIn("var(--warn)", html)

    def test_other_cards_have_no_fc_sync_line(self):
        html = self.provider_card(dict(self.fc_provider(), type="xtream"))
        self.assertIn(">Xtream</span>", html)
        self.assertNotIn("turned on in FastChannels", html)

    def test_provider_dialog_has_a_fastchannels_type_with_one_url_field(self):
        src = source("providers.js")
        fn = re.search(r"^function editModal\(.*?^}\n", src, re.S | re.M).group(0)
        blank = re.search(r"^function blankLine\(.*?^}\n", src, re.S | re.M).group(0)
        script = (self.PROVIDER_STUBS + blank + fn + """
let body = ""; const openModal = (o) => { body = o.body; throw new Error("stop"); };
const p = %s; try { editModal(p); } catch (e) { if (e.message !== "stop") throw e; }
console.log(JSON.stringify(body));""")
        fc = run(script % json.dumps(self.fc_provider()))
        self.assertIn('data-type="fastchannels"', fc)
        self.assertIn(">FastChannels</button>", fc)
        self.assertIn('placeholder="http://host:5523"', fc)
        self.assertEqual(fc.count('id="fServer"'), 1)
        # the dialog hides Xtream and M3U-only fields and the lines editor for this type
        self.assertIn("data-fc", fc)
        self.assertIn("[data-lines]", src)

    def test_fc_stream_pill_text_and_escaping(self):
        fn = re.search(r"^const fcPill = .*?;\n", source("channels.js"), re.S | re.M).group(0)
        got = run("const icon = () => ''; const esc = (s) => String(s).replace(/</g, '&lt;');" + fn +
                  "console.log(JSON.stringify([fcPill({fc_state: 'pending review'}), fcPill({fc_state: ''}), fcPill({}), fcPill({fc_state: '<b>'})]))")
        self.assertIn("pending review", got[0])
        self.assertIn("badge-warn", got[0])
        self.assertEqual(got[1:3], ["", ""])
        self.assertIn("&lt;b>", got[3])

    def test_catalog_rows_and_stream_editor_use_the_fc_pill(self):
        src = source("channels.js")
        self.assertGreaterEqual(src.count("fcPill(s)"), 2)


if __name__ == "__main__":
    unittest.main()
