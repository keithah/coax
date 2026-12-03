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

    def test_an_event_channel_is_not_counted_as_unmatched(self):
        src = source("channels.js")
        grab = lambda pat: re.search(pat, src, re.S | re.M).group(0)
        pieces = "".join([grab(r"^const leftAsIs = .*?;$"), grab(r"^function guideNeed\(.*?^}\n"),
                          grab(r"^const hasGuide = .*?^};\n"), grab(r"^const unmatched = .*?;$"),
                          grab(r"^function currentGuide\(.*?^}\n")])
        script = """
const S = { lineups: [], pending: new Map() };
const lineupsOf = () => []; const esc = (s) => String(s); const stationLabel = () => ''; const confidenceHtml = () => '';
%s
const ev = { id: 1, name: "Slot", event: true, guide: { mode: "xmltv", xmltv_id: "" } };
const plain = { id: 2, name: "CNN", guide: { mode: "xmltv", xmltv_id: "" } };
console.log(JSON.stringify([unmatched(ev), unmatched(plain), currentGuide(ev)]));""" % pieces
        got = run(script)
        self.assertEqual(got[:2], [False, True])
        self.assertIn("XMLTV · event", got[2])


if __name__ == "__main__":
    unittest.main()
