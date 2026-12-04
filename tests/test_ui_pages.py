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


    # -- Lineups page: Channel collections
    def lineups_fn(self, name):
        return re.search(r"^(async )?function %s\(.*?^}\n" % name, source("lineups.js"), re.S | re.M).group(0)

    def test_collections_list_renders_switches(self):
        stubs = ("const esc = (s) => String(s); const icon = () => ''; const fmtInt = (n) => String(n);"
                 "const switchHtml = (n, on, l, attrs) => `<sw ${on ? 'on' : 'off'} ${attrs}>`;"
                 "const openCols = new Set();")
        cols = {"main": {"in_dvr": True, "error": "", "groups": [
            {"name": "News", "count": 3, "on": True, "mode": "shared", "target": "News"},
            {"name": "Sports \u26bd", "count": 2, "on": True, "mode": "mine", "target": "Sports \u26bd"},
            {"name": "Kids", "count": 5, "on": False, "mode": None, "target": None}]}}
        got = run(stubs + "const cols = %s;" % json.dumps(cols) + self.lineups_fn("collectionsBlock")
                  + "console.log(JSON.stringify([collectionsBlock({id: 'main'}), collectionsBlock({id: 'x'})]))")
        html = got[0]
        self.assertIn("2 groups in Channels DVR", html)
        self.assertEqual(html.count("<sw on"), 2)
        self.assertEqual(html.count("<sw off"), 1)
        self.assertIn('data-col="Kids"', html)
        self.assertIn("Added to your collection", html)
        self.assertIn("In Channels DVR", html)
        self.assertEqual(got[1], "")     # not loaded yet: nothing

    def test_collections_load_error_shows_with_retry(self):
        stubs = ("const esc = (s) => String(s); const icon = () => ''; const fmtInt = (n) => String(n);"
                 "const switchHtml = () => ''; const openCols = new Set();")
        got = run(stubs + "const cols = {main: {error: 'Channels DVR answered 500'}};" + self.lineups_fn("collectionsBlock")
                  + "console.log(JSON.stringify(collectionsBlock({id: 'main'})))")
        self.assertIn("Channels DVR answered 500", got)
        self.assertIn("data-cols-retry", got)

    def test_status_is_refreshed_until_the_sync_is_done(self):
        script = """
const cols = {}; let reads = 0;
const loadCols = async (l) => { reads++; cols[l.id] = { syncing: reads < 3 }; };
const setTimeout = (f) => { f(); };
const watching = new Map();
%s
watchCols({id: 'main'}).then(() => console.log(JSON.stringify(reads)));""" % self.lineups_fn("watchCols")
        self.assertEqual(run(script), 3)

    def test_collection_rows_offer_both_ways_and_say_what_off_does(self):
        stubs = ("const esc = (s) => String(s); const icon = () => ''; const fmtInt = (n) => String(n);"
                 "const switchHtml = () => ''; const openCols = new Set();")
        cols = {"main": {"in_dvr": True, "error": "", "groups": [
            {"name": "A", "count": 1, "on": True, "mode": "mine", "separate": True, "target": "A (coax)"},
            {"name": "B", "count": 1, "on": True, "mode": "mine", "separate": False, "target": "B"},
            {"name": "C", "count": 1, "on": False, "mode": "shared", "elsewhere": True, "target": "C"},
            {"name": "D", "count": 1, "on": False, "mode": "mine", "elsewhere": False, "target": "D"}]}}
        html = run(stubs + "const cols = %s;" % json.dumps(cols) + self.lineups_fn("collectionsBlock")
                   + "console.log(JSON.stringify(collectionsBlock({id: 'main'})))")
        self.assertEqual(html.count('data-col-mode="shared"'), 1)          # only the separate one can go back
        self.assertIn("Add to your collection instead", html)
        self.assertIn("another lineup still puts it in Channels DVR", html)
        self.assertIn("coax deletes its collection", html)

    def test_clash_title_is_escaped_once(self):
        fn = self.lineups_fn("askClash")
        self.assertIn("title: `“${clash.name}”", fn)

    def test_one_status_watcher_per_lineup(self):
        script = """
const cols = {}; let reads = 0; const timers = [];
const loadCols = async (l) => { reads++; cols[l.id] = { syncing: reads < 4 }; };
const setTimeout = (f) => { timers.push(f); };
const watching = new Map();
%s
const tick = async () => { while (timers.length) { timers.shift()(); await new Promise((r) => queueMicrotask(r)); await null; await null; } };
watchCols({id: 'main'}); watchCols({id: 'main'}); watchCols({id: 'main'});
(async () => { for (let i = 0; i < 20; i++) await tick(); console.log(JSON.stringify(reads)); })();""" % self.lineups_fn("watchCols")
        self.assertEqual(run(script), 4)

    def test_switch_posts_group_and_on(self):
        script = """
const sent = [];
const api = { setLineupCollection: async (id, body) => { sent.push([id, body]); return { groups: [] }; } };
const cols = {}; const askClash = async () => 'shared';
%s
setCollection({id: 'main'}, 'News', true).then((ok) => console.log(JSON.stringify([ok, sent])));""" % self.lineups_fn("setCollection")
        self.assertEqual(run(script), [True, [["main", {"group": "News", "on": True}]]])

    def test_clash_answer_is_sent_again(self):
        script = """
const sent = [];
const api = { setLineupCollection: async (id, body) => {
  sent.push(body);
  if (!body.clash) { const e = new Error('clash'); e.status = 409; e.body = { clash: { name: 'news', items: 4 } }; throw e; }
  return { groups: [] }; } };
const cols = {}; const askClash = async (group, clash) => (clash.items === 4 ? 'shared' : null);
%s
setCollection({id: 'main'}, 'News', true).then((ok) => console.log(JSON.stringify([ok, sent])));""" % self.lineups_fn("setCollection")
        self.assertEqual(run(script), [True, [{"group": "News", "on": True},
                                              {"group": "News", "on": True, "clash": "shared"}]])

    def test_clash_dialog_defaults_to_add(self):
        script = """
const esc = (s) => String(s); let opened;
const openModal = (o) => { opened = o; const btns = {};
  const el = { querySelector: (sel) => (btns[sel] = btns[sel] || { sel, focus() { opened.focused = sel; } }) };
  return { el, close: () => o.onClose && o.onClose() }; };
const setTimeout = (f) => f();
%s
askClash('Sports', { name: 'sports', items: 12 });
console.log(JSON.stringify([opened.title, opened.foot, opened.focused]));""" % self.lineups_fn("askClash")
        title, foot, focused = run(script)
        self.assertIn("sports", title)
        self.assertIn("Add to your collection", foot)
        self.assertIn("Make a separate one", foot)
        self.assertLess(foot.index("Make a separate one"), foot.index("Add to your collection"))
        self.assertEqual(focused, "[data-shared]")

if __name__ == "__main__":
    unittest.main()
