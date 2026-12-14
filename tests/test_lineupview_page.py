"""The Channels page's lineup view (pages/lineupview.js), run in Node with the real ui.js helpers (skipped without Node)."""
import json
import os
import re
import shutil
import subprocess
import unittest

WEB = os.path.join(os.path.dirname(__file__), "..", "app", "web")
NODE = shutil.which("node") or ("/usr/local/bin/node" if os.path.exists("/usr/local/bin/node") else None)


def read(*path):
    with open(os.path.join(WEB, *path), encoding="utf-8") as f:
        return f.read()


def plain(source):
    """A module as plain script: without its imports and exports."""
    return re.sub(r"^export ", "", re.sub(r"^import .*?;\n", "", source, flags=re.M | re.S), flags=re.M)


PROVIDERS = [{"id": "p1", "name": "Alpha TV"}, {"id": "p2", "name": "Beta IPTV"}]


def stream(provider, sid, **more):
    return {"provider": provider, "stream_id": sid, "name": "Stream %s" % sid, **more}


def channel(cid, name, *streams, **more):
    return {"id": cid, "name": name, "number": str(cid), "lineups": ["main"], "streams": list(streams), **more}


def view_row(lineup, cid, number, name, diff=(), game=False):
    return {"key": "%s:coax-%s" % (lineup, ("game-%s" % cid) if game else cid), "lineup": lineup,
            "channel": None if game else cid, "game": game, "number": number, "name": name, "station": "",
            "diff": list(diff)}


RACCOON = channel(1, "Raccoon Network HD", stream("p1", "11"), stream("p2", "21"))
CATS = channel(2, "Cat Courtroom", stream("p2", "22"))
SLOT = channel(3, "Event 01", stream("p1", "13"), event=True)
OFF = channel(4, "Llama Weather", stream("p1", "14"), enabled=False)
NOLINEUP = channel(5, "Otter Cooking", stream("p1", "15"), lineups=[])
CHANNELS = [RACCOON, CATS, SLOT, OFF, NOLINEUP]
VIEW = {
    "checked": True, "checked_at": 0, "error": "",
    "lineups": [{"id": "main", "name": "Main", "added": True, "number_note": ""},
                {"id": "kids", "name": "Kids", "added": True, "number_note": ""}],
    # The view's own order: Cat Courtroom first, a game channel between, Raccoon in both lineups.
    "rows": [view_row("main", 2, "5", "Cat Courtroom"), view_row("main", 6000, "6000", "Ferrets at Badgers", game=True),
             view_row("main", 1, "9", "Raccoon Network HD"), view_row("kids", 1, "101", "Raccoon Network HD")],
    "extra": [], "not_sent": {"3": "event", "4": "off", "5": "no_lineup"},
    "others": [{"source": "Antenna", "number": "4.1", "name": "WXYZ", "station": "1234"}],
    "matches": {},
}


@unittest.skipUnless(NODE, "node is not installed")
class LineupViewPageTests(unittest.TestCase):
    def run_js(self, body):
        script = """
globalThis.document = { addEventListener() {} };
%s
%s
const out = (() => { %s })();
console.log(JSON.stringify(out));
""" % (plain(read("ui.js")), plain(read("pages", "lineupview.js")), body)
        out = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
        if out.returncode:
            raise AssertionError(out.stderr)
        return json.loads(out.stdout)

    def rows(self, tab, lineup=""):
        return self.run_js("return tabRows(%s, %s, %s, %s).map((e) => [e.key, e.channel && e.channel.id, e.row && e.row.number, e.reason]);"
                           % (json.dumps(tab), json.dumps(VIEW), json.dumps(CHANNELS), json.dumps(lineup)))

    def test_dvr_tab_keeps_view_order_and_games(self):
        got = self.rows("dvr")
        self.assertEqual([k for k, *_ in got], ["main:coax-2", "main:coax-game-6000", "main:coax-1", "kids:coax-1"])
        self.assertEqual(got[1][1], None)           # a game has no channel
        self.assertEqual(got[1][2], "6000")
        self.assertEqual([k for k, *_ in self.rows("dvr", "kids")], ["kids:coax-1"])

    def test_channel_in_two_lineups_is_two_rows_one_id(self):
        got = self.rows("dvr")
        self.assertEqual([(cid, n) for _, cid, n, _ in got if cid == 1], [(1, "9"), (1, "101")])
        counts = self.run_js("return tabCounts(%s, %s);" % (json.dumps(VIEW), json.dumps(CHANNELS)))
        self.assertEqual(counts, {"dvr": 4, "events": 1, "off": 2, "others": 1})
        one = dict(VIEW, rows=[r for r in VIEW["rows"] if r["channel"] == 1])
        self.assertEqual(self.run_js("return tabCounts(%s, %s).dvr;" % (json.dumps(one), json.dumps(CHANNELS))), 2)

    def test_event_and_off_tabs_split_by_reason(self):
        self.assertEqual(self.rows("events"), [["ch:3", 3, None, "event"]])
        self.assertEqual(self.rows("off"), [["ch:4", 4, None, "off"], ["ch:5", 5, None, "no_lineup"]])
        self.assertEqual(self.rows("off", "main"), [["ch:4", 4, None, "off"]])   # a lineup narrows to its members
        others = self.rows("others")
        self.assertEqual(others, [["other:0", None, "4.1", ""]])

    def test_first_pill_is_marked_and_disabled_stream_shown(self):
        ch = channel(7, "Raccoon Network HD", stream("p2", "71", disabled=True), stream("p1", "72"),
                     stream("p2", "73", missing=True))
        html = self.run_js("return pillsHtml(%s, %s);" % (json.dumps(ch), json.dumps(PROVIDERS)))
        pills = re.findall(r'<span class="ppill([^"]*)"[^>]*>(.*?)</span>(?=<span class="ppill|$)', html)
        self.assertEqual(len(pills), 3)
        self.assertEqual([p[0].split() for p in pills], [["off"], ["first"], ["gone"]])   # a disabled stream never plays first
        self.assertIn("Beta IPTV", pills[0][1])
        self.assertIn("Alpha TV", pills[1][1])
        self.assertIn("disabled", html)
        self.assertIn("vanished", html)
        self.assertEqual(self.run_js("return pillsHtml(%s, []);" % json.dumps(channel(8, "None"))), "")

    def test_badge_priority(self):
        two = [stream("p1", "1"), stream("p2", "2")]
        held = "new Map([[9, { guide: { cands: [{ station_id: '1' }] }, backups: [] }]])"

        def badge(entry, pending="new Map()"):
            html = self.run_js("return rowBadge(%s, %s);" % (json.dumps(entry), pending))
            return re.sub(r"<[^>]+>", "", html).strip()

        full = channel(9, "Raccoon", *two, guide_doubt="Another station has this name", missing_streams=1)
        row = view_row("main", 9, "9", "Raccoon", diff=["number"])
        self.assertEqual(badge({"channel": full, "row": row}, held), "DVR differs")
        self.assertEqual(badge({"channel": full, "row": dict(row, diff=[])}, held), "Guide doubt")
        self.assertEqual(badge({"channel": dict(full, guide_doubt=""), "row": None}, held), "Stream vanished")
        lone = channel(9, "Raccoon", stream("p1", "1"))
        self.assertEqual(badge({"channel": lone, "row": None}, held), "No backup")
        self.assertEqual(badge({"channel": channel(9, "Raccoon", *two), "row": None}, held), "To review")
        self.assertEqual(badge({"channel": channel(9, "Raccoon", *two), "row": None}), "")
        game = view_row("main", 6000, "6000", "Ferrets at Badgers", game=True)
        self.assertEqual(badge({"channel": None, "row": game}), "")


if __name__ == "__main__":
    unittest.main()
