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
%s
const out = (() => { %s })();
console.log(JSON.stringify(out));
""" % (plain(read("ui.js")), plain(read("selection.js")), plain(read("pages", "lineupview.js")), body)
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
        self.assertEqual(self.run_js("return tabCounts(%s, %s).dvr;" % (json.dumps(one), json.dumps([RACCOON]))), 2)

    def test_event_and_off_tabs_split_by_reason(self):
        self.assertEqual(self.rows("events"), [["ch:3", 3, None, "event"]])
        self.assertEqual(self.rows("off"), [["ch:4", 4, None, "off"], ["ch:5", 5, None, "no_lineup"]])
        self.assertEqual(self.rows("off", "main"), [["ch:4", 4, None, "off"]])   # a lineup narrows to its members
        others = self.rows("others")
        self.assertEqual(others, [["other:0", None, "4.1", ""]])

    def test_tv_only_channel_sent_by_one_lineup_is_off_only_in_the_other(self):
        view = dict(VIEW, rows=[view_row("main", 1, "9", RACCOON["name"])],
                    not_sent={"2": "tv_only"}, tv_only_by_lineup={"main": [2], "kids": [1, 2]})
        channels = [dict(ch, lineups=["main", "kids", "broken"]) for ch in (RACCOON, CATS)]
        got = self.run_js("""
const view = %s, channels = %s;
return ["", "main", "kids", "broken"].map((lid) => [
  tabCounts(view, channels, lid).dvr,
  tabRows("off", view, channels, lid).map((e) => [e.channel.id, e.reason]),
]);
""" % (json.dumps(view), json.dumps(channels)))
        self.assertEqual(got, [[1, [[2, "tv_only"]]], [1, [[2, "tv_only"]]],
                               [0, [[1, "tv_only"], [2, "tv_only"]]], [0, []]])

    def test_first_pill_is_marked_and_disabled_stream_shown(self):
        ch = channel(7, "Raccoon Network HD", stream("p2", "71", disabled=True), stream("p1", "72"),
                     stream("p2", "73", missing=True))
        html = self.run_js("return pillsHtml(%s, %s);" % (json.dumps(ch), json.dumps(PROVIDERS)))
        text = re.sub(r"<[^>]+>", "", html)
        self.assertIn("Beta IPTV (disabled)", text)
        self.assertIn("Alpha TV (plays first)", text)
        self.assertIn("Beta IPTV (vanished)", text)
        self.assertIn('<span class="sr-only">(plays first)</span>', html)
        pills = []
        for part in html.split('<span class="ppill')[1:]:
            m = re.match(r'([^"]*)"', part)
            pills.append((m.group(1), re.sub(r"<[^>]+>", "", part.split("</span>")[0])))
        self.assertEqual(len(pills), 3)
        self.assertEqual([p[0].split() for p in pills], [["off"], ["first"], ["gone"]])   # a disabled stream never plays first
        self.assertIn("Beta IPTV", pills[0][1])
        self.assertIn("Alpha TV", pills[1][1])
        self.assertEqual(self.run_js("return pillsHtml(%s, []);" % json.dumps(channel(8, "None"))), "")

    def test_a_vanished_stream_is_not_marked_first(self):
        ch = channel(7, "Raccoon Network HD", stream("p2", "71", missing=True), stream("p1", "72"))
        html = self.run_js("return pillsHtml(%s, %s);" % (json.dumps(ch), json.dumps(PROVIDERS)))
        self.assertEqual(re.findall(r'class="ppill([^"]*)"', html), [" gone", " first"])

    def test_pill_marks_the_effective_first_by_provider_type(self):
        # Round 44: the hub tries FastChannels before IPTV regardless of saved order, so the
        # FastChannels pill (second saved) is the one marked plays first.
        ch = channel(7, "Raccoon Network HD", stream("p1", "72"), stream("p9", "71"))
        providers = [{"id": "p1", "name": "Alpha TV", "type": "xtream"},
                     {"id": "p9", "name": "FastCo", "type": "fastchannels"}]
        html = self.run_js("return pillsHtml(%s, %s);" % (json.dumps(ch), json.dumps(providers)))
        self.assertEqual(re.findall(r'class="ppill([^"]*)"', html), ["", " first"])
        self.assertIn("FastCo (plays first)", re.sub(r"<[^>]+>", "", html))

    def test_is_playable_excludes_a_switched_off_provider(self):
        # Round 9: isPlayable is exported and is the one "can play" test (not disabled, not vanished,
        # provider on); the pills mark the first playable stream and name a provider-off stream.
        got = self.run_js("return [isPlayable({}), isPlayable({disabled: true}), isPlayable({missing: true}),"
                          " isPlayable({provider_off: true})];")
        self.assertEqual(got, [True, False, False, False])
        ch = channel(7, "Raccoon Network HD", stream("p1", "71", provider_off=True), stream("p1", "72"))
        html = self.run_js("return pillsHtml(%s, %s);" % (json.dumps(ch), json.dumps(PROVIDERS)))
        # Round 19: the provider-off pill carries its own class, like blocked/vanished ones.
        self.assertEqual(re.findall(r'class="ppill([^"]*)"', html), [" prov-off", " first"])
        text = re.sub(r"<[^>]+>", "", html)
        self.assertIn("Alpha TV (provider off)", text)
        self.assertIn("Alpha TV (plays first)", text)
        self.assertIn("provider switched off", html)

    def test_plan_use_first_ignores_a_switched_off_provider(self):
        # Round 9: a provider-off stream is never the pick and never the stream that plays first.
        # Ahead of p2's B sits A (provider off) and a playable p1 stream, so the plan is a real
        # change (from that playable stream to B), not an already-first skip.
        ch = channel(1, "Raccoon Network HD", stream("p1", "11", provider_off=True),
                     stream("p1", "12"), stream("p2", "21"))
        got = self.run_js("return planUseFirst('p2', %s, {});" % json.dumps([ch]))
        self.assertEqual(got["skipped"], [])
        self.assertEqual(len(got["changes"]), 1)
        c = got["changes"][0]
        self.assertEqual(c["from"], {"provider": "p1", "stream_id": "12", "name": "Stream 12"})
        self.assertEqual(c["to"], {"provider": "p2", "stream_id": "21", "name": "Stream 21"})
        self.assertEqual(c["streams"], [{"provider": "p2", "stream_id": "21"},
                                        {"provider": "p1", "stream_id": "11"},
                                        {"provider": "p1", "stream_id": "12"}])
        # The provider's first playable stream is the pick: its provider-off stream is passed over.
        ch2 = channel(1, "Raccoon Network HD", stream("p2", "21"),
                      stream("p1", "11", provider_off=True), stream("p1", "12"))
        got2 = self.run_js("return planUseFirst('p1', %s, {});" % json.dumps([ch2]))
        self.assertEqual(got2["changes"][0]["to"]["stream_id"], "12")
        self.assertEqual([x["stream_id"] for x in got2["changes"][0]["choices"]], ["12"])
        # Only a provider-off stream from the provider: no playable pick, and no match is added
        # (the channel already holds a stream from that provider).
        ch3 = channel(2, "Cat Courtroom", stream("p2", "22"), stream("p1", "11", provider_off=True))
        got3 = self.run_js("return planUseFirst('p1', %s, %s);"
                           % (json.dumps([ch3]), json.dumps({"2": {"p1": [{"stream_id": "19", "name": "West"}]}})))
        self.assertEqual(got3, {"changes": [], "skipped": [{"id": 2, "name": "Cat Courtroom"}]})

    def test_plan_use_first_reports_when_another_type_still_plays_first(self):
        # Round 44: putting an IPTV stream first in saved order cannot beat a FastChannels
        # stream at tune time (hub type precedence): the plan says so instead of promising.
        providers = [{"id": "p1", "name": "Alpha TV", "type": "xtream"},
                     {"id": "p9", "name": "FastCo", "type": "fastchannels"}]
        ch = channel(1, "Raccoon Network HD", stream("p9", "91"), stream("p1", "11"), stream("p9", "92"))
        got = self.run_js("return planUseFirst('p1', %s, {}, %s);" % (json.dumps([ch]), json.dumps(providers)))
        c = got["changes"][0]
        self.assertEqual((c["playsFirst"], c["winnerAfter"]["provider"], c["from"]["provider"]), (False, "p9", "p9"))
        got2 = self.run_js("return planUseFirst('p9', %s, {}, %s);" % (json.dumps([ch]), json.dumps(providers)))
        self.assertTrue(got2["changes"][0]["playsFirst"])   # within the winning type it does play first

    def test_plan_use_first_winner_ignores_unavailable_higher_ranked_streams(self):
        # Round 45: the predicted winner uses hydrated streams: a missing HDHomeRun stream, a
        # switched-off FastChannels provider, or an fc-blocked FastChannels stream ahead of the
        # IPTV pick does not make the preview claim another type still plays first.
        providers = [{"id": "p1", "name": "Alpha TV", "type": "xtream"},
                     {"id": "p9", "name": "FastCo", "type": "fastchannels"},
                     {"id": "p8", "name": "TunerCo", "type": "hdhomerun"}]
        for ahead in (stream("p8", "81", missing=True), stream("p9", "91", provider_off=True),
                      stream("p9", "91", fc_state="blocked")):
            ch = channel(1, "Raccoon Network HD", ahead, stream("p1", "11"), stream("p1", "12"))
            got = self.run_js("return planUseFirst('p1', %s, {}, %s);" % (json.dumps([ch]), json.dumps(providers)))
            c = got["changes"][0]
            self.assertEqual((c["playsFirst"], c["winnerAfter"]["provider"], c["from"]["provider"]), (True, "p1", "p1"))

    def test_a_stale_diff_gets_no_sync_badge(self):
        # Round 26: from a historical (stale) comparison, a row diff badges nothing (the header
        # already says the DVR is not answering); a current diff still says DVR differs.
        entry = {"channel": channel(1, "Raccoon", stream("p1", "1"), stream("p1", "2")),
                 "row": {"diff": ["number"]}}
        stale = self.run_js("return rowBadge(%s, new Map(), true);" % json.dumps(entry))
        fresh = self.run_js("return rowBadge(%s, new Map(), false);" % json.dumps(entry))
        self.assertNotIn("DVR differs", stale)
        self.assertIn("DVR differs", fresh)

    def test_no_backup_badge_counts_only_playable_streams(self):
        # Round 9: rowBadge counts playable streams, so a provider-off stream is no backup.
        # Round 30: two copies of the same stream are one feed, still no backup.
        ch = channel(9, "Raccoon", stream("p1", "1", provider_off=True), stream("p1", "2"))
        html = self.run_js("return rowBadge(%s, new Map());" % json.dumps({"channel": ch, "row": None}))
        self.assertEqual(re.sub(r"<[^>]+>", "", html).strip(), "No backup")
        dup = channel(9, "Raccoon", stream("p1", "1"), stream("p1", "1"))
        html = self.run_js("return rowBadge(%s, new Map());" % json.dumps({"channel": dup, "row": None}))
        self.assertEqual(re.sub(r"<[^>]+>", "", html).strip(), "No backup")

    def test_a_fastchannels_blocked_stream_is_not_playable_or_first(self):
        # Round 11: isPlayable also excludes fc_state (a stream FastChannels reports blocked), so the
        # pills mark the next stream first, planUseFirst picks the next playable one, and a lone
        # playable stream behind a blocked one is no backup.
        self.assertEqual(self.run_js("return [isPlayable({fc_state: 'blocked'}), isPlayable({fc_state: ''}), isPlayable({})];"),
                         [False, True, True])
        ch = channel(7, "Raccoon Network HD", stream("p1", "71", fc_state="blocked"), stream("p1", "72"))
        html = self.run_js("return pillsHtml(%s, %s);" % (json.dumps(ch), json.dumps(PROVIDERS)))
        # Round 19: the blocked pill carries its own class, like gone/prov-off ones.
        self.assertEqual(re.findall(r'class="ppill([^"]*)"', html), [" blocked", " first"])
        plan_ch = channel(1, "Raccoon Network HD", stream("p2", "21"),
                          stream("p1", "11", fc_state="blocked"), stream("p1", "12"))
        got = self.run_js("return planUseFirst('p1', %s, {});" % json.dumps([plan_ch]))
        self.assertEqual(got["skipped"], [])
        self.assertEqual(got["changes"][0]["to"]["stream_id"], "12")
        self.assertEqual(got["changes"][0]["from"]["stream_id"], "21")
        self.assertEqual([x["stream_id"] for x in got["changes"][0]["choices"]], ["12"])
        badge_ch = channel(9, "Raccoon", stream("p1", "1", fc_state="blocked"), stream("p1", "2"))
        html = self.run_js("return rowBadge(%s, new Map());" % json.dumps({"channel": badge_ch, "row": None}))
        self.assertEqual(re.sub(r"<[^>]+>", "", html).strip(), "No backup")

    def test_plan_use_first_with_alternatives_keeps_the_current_first_as_a_choice(self):
        # Round 12: the already-first skip applies only when the provider has exactly one playable stream
        # on the channel and it already plays first; with alternatives the current first stays a choice.
        ch = channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p2", "22"), stream("p1", "11"))
        got = self.run_js("return planUseFirst('p2', %s, {});" % json.dumps([ch]))
        self.assertEqual(got["skipped"], [])
        self.assertEqual(len(got["changes"]), 1)
        change = got["changes"][0]
        self.assertEqual([x["stream_id"] for x in change["choices"]], ["21", "22"])
        self.assertEqual(change["from"], {"provider": "p2", "stream_id": "21", "name": "Stream 21"})
        self.assertEqual(change["to"], {"provider": "p2", "stream_id": "21", "name": "Stream 21"})
        # The provider's sole playable stream already plays first: nothing to plan.
        sole = channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11"))
        self.assertEqual(self.run_js("return planUseFirst('p2', %s, {});" % json.dumps([sole])),
                         {"changes": [], "skipped": []})
        # Round 14: with a disabled ref ahead of the already-first stream, the default choice keeps
        # the stored order exactly (applying it unchecked reshuffles nothing); choosing the other
        # stream in the picker is what puts that one first.
        ch2 = channel(1, "Raccoon Network HD", stream("p2", "20", disabled=True), stream("p2", "21"),
                      stream("p2", "22"), stream("p1", "11"))
        got2 = self.run_js("return planUseFirst('p2', %s, {});" % json.dumps([ch2]))
        self.assertEqual(len(got2["changes"]), 1)
        self.assertEqual(got2["changes"][0]["streams"], [
            {"provider": "p2", "stream_id": "20", "disabled": True},
            {"provider": "p2", "stream_id": "21"},
            {"provider": "p2", "stream_id": "22"},
            {"provider": "p1", "stream_id": "11"}])

    def test_number_clashes_ignore_event_source_holders(self):
        # Round 13: an event source holds no number in any output (it is never listed), so its stored
        # number cannot clash; a game row holder (no event flag) still can.
        # Round 17: the holders' numbers are set with number= (the third positional is streams).
        chans = [channel(1, "Target", number="", lineups=["main"]),
                 channel(2, "Event 01", number="40", lineups=["main"], event=True)]
        got = self.run_js("return numberClashes([1], %s, 40, 1, false);" % json.dumps(chans))
        self.assertEqual(got, [])
        chans.append({"id": "game:main:40", "number": "40", "lineups": ["main"], "enabled": True})
        got = self.run_js("return numberClashes([1], %s, 40, 1, false);" % json.dumps(chans))
        self.assertEqual(got, ["40"])
        # Round 14: an event source being renumbered cannot clash either, but keeps its place in
        # the sequence, so the next target still gets the following number.
        chans2 = [channel(1, "Event 01", number="", lineups=["main"], event=True),
                  channel(2, "Holder", number="40", lineups=["main"]),
                  channel(3, "Next", number="", lineups=["main"])]
        got = self.run_js("return numberClashes([1, 3], %s, 40, 1, false);" % json.dumps(chans2))
        self.assertEqual(got, [])
        # Round 15: an earlier event target assigned the same rounded number does not double the
        # next target either (40.01 and 40.02 both round to 40.0; the event source sends neither).
        chans3 = [channel(1, "Event 01", number="", lineups=["main"], event=True),
                  channel(3, "Next", number="", lineups=["main"])]
        got = self.run_js("return numberClashes([1, 3], %s, 40.01, 0.01, false);" % json.dumps(chans3))
        self.assertEqual(got, [])

    def test_pills_name_a_fastchannels_blocked_stream(self):
        # Round 15: a FastChannels-blocked first stream is skipped for "plays first" and its pill
        # (tooltip and accessible text) says why it cannot play, like disabled/vanished ones.
        ch = channel(7, "Raccoon Network HD", stream("p1", "71", fc_state="inactive"), stream("p1", "72"))
        html = self.run_js("return pillsHtml(%s, %s);" % (json.dumps(ch), json.dumps(PROVIDERS)))
        # Round 19: the blocked pill carries its own class too, not only its tooltip text.
        self.assertEqual(re.findall(r'class="ppill([^"]*)"', html), [" blocked", " first"])
        self.assertIn("blocked by FastChannels", html)
        self.assertIn("(FastChannels blocked)", html)

    def test_a_channel_the_view_does_not_know_yet_is_on_the_dvr_tab(self):
        new = channel(9, "Mole Mysteries", stream("p1", "19"))
        got = self.run_js("return tabRows('dvr', %s, %s).slice(-1).map((e) => [e.key, e.channel.id, e.row]);"
                          % (json.dumps(VIEW), json.dumps(CHANNELS + [new])))
        self.assertEqual(got, [["ch:9", 9, None]])
        self.assertEqual(self.run_js("return tabRows('dvr', %s, %s, 'kids').length;" % (json.dumps(VIEW), json.dumps(CHANNELS + [new]))), 1)
        off = self.run_js("return tabRows('off', %s, %s).map((e) => e.key);" % (json.dumps(VIEW), json.dumps(CHANNELS + [new])))
        self.assertNotIn("ch:9", off)

    def test_tab_channels_are_each_channel_once_and_tab_with_finds_the_first_tab(self):
        ids = self.run_js("return tabChannels('dvr', %s, %s).map((c) => c.id);" % (json.dumps(VIEW), json.dumps(CHANNELS)))
        self.assertEqual(ids, [2, 1])
        # Round 22: tabCounts honors the picked lineup, like the rows do.
        self.assertEqual(self.run_js("return tabCounts(%s, %s, 'kids').dvr;" % (json.dumps(VIEW), json.dumps(CHANNELS))), 1)
        # Suggestions held only for the switched-off channel: the Off tab holds them, not the DVR tab.
        self.assertEqual(self.run_js("return tabWith(%s, %s, '', (c) => c.id === 4);" % (json.dumps(VIEW), json.dumps(CHANNELS))), "off")
        self.assertEqual(self.run_js("return tabWith(%s, %s, '', (c) => c.id === 2);" % (json.dumps(VIEW), json.dumps(CHANNELS))), "dvr")
        self.assertEqual(self.run_js("return tabWith(%s, %s, '', () => false);" % (json.dumps(VIEW), json.dumps(CHANNELS))), "")

    def test_shift_range_over_twin_rows_maps_row_keys_to_channels(self):
        # Round 20: the twins are separated by other rows (Main Raccoon, Main Cat, Main Dog,
        # Kids Raccoon), so resolving the Kids anchor to Raccoon's first row by channel id
        # would stretch the range over Cat and select it too.
        local_view = {"checked": True, "checked_at": 0, "error": "",
                      "lineups": VIEW["lineups"],
                      "rows": [view_row("main", 1, "1", "Raccoon Network HD"), view_row("main", 2, "5", "Cat Courtroom"),
                               view_row("main", 3, "6", "Dog Days"), view_row("kids", 1, "101", "Raccoon Network HD")],
                      "extra": [], "not_sent": {}, "others": [], "matches": {}}
        local_channels = [RACCOON, CATS, channel(3, "Dog Days", stream("p1", "13"), lineups=["main"])]
        rows = self.run_js("return tabRows('dvr', %s, %s);" % (json.dumps(local_view), json.dumps(local_channels)))
        rng = lambda a, b, shift=True: self.run_js("return rangeIds(%s, %s, %s, %s);" % (json.dumps(rows), json.dumps(a), json.dumps(b), json.dumps(shift)))
        self.assertEqual(rng("kids:coax-1", "main:coax-3"), [3, 1])   # Dog and Raccoon only, never Cat
        self.assertEqual(rng("main:coax-1", "kids:coax-1"), [1, 2, 3])
        self.assertEqual(rng(None, "main:coax-1"), [1])
        self.assertEqual(rng("main:coax-2", "kids:coax-1", False), [1])

    def test_number_clashes_with_channels_outside_the_renumbered_ones(self):
        chans = [dict(channel(1, "A"), number="1"), dict(channel(2, "B"), number="2"), dict(channel(3, "C"), number="3", enabled=False),
                 dict(channel(4, "D"), number="10")]
        clash = lambda ids, start, step=1, only=False: self.run_js("return numberClashes(%s, %s, %s, %s, %s);" % (
            json.dumps(ids), json.dumps(chans), start, step, json.dumps(only)))
        # Round 28: disabled C is sent by no lineup, so its given 1 cannot clash; D takes 2, held by B.
        self.assertEqual(clash([3, 4], 1), ["2"])
        self.assertEqual(clash([3, 4], 3), [])                   # their own numbers are free to reuse
        self.assertEqual(clash([3, 4], 2, 1, True), ["2"])      # only D (enabled) is numbered
        self.assertEqual(clash([1, 2], 9.5, 0.5), ["10"])

    def test_number_clashes_are_per_lineup_and_server_rounded(self):
        a = dict(channel(1, "A"), number="10", lineups=["x"])
        b = dict(channel(2, "B"), number="20", lineups=["y"])
        c = dict(channel(3, "C"), number="30", lineups=["x"], enabled=False)
        chans = [a, b, c]
        clash = lambda ids, start, step=1, only=False: self.run_js(
            "return numberClashes(%s, %s, %s, %s, %s);" % (json.dumps(ids), json.dumps(chans), start, step, json.dumps(only)))
        self.assertEqual(clash([2], 10), [])          # B is only in Y; A's 10 in X does not clash
        self.assertEqual(clash([1], 30), [])          # Round 28: C is disabled, so its 30 is sent by no lineup and holds nothing
        self.assertEqual(clash([1], 10.04), [])   # 10.04 saves as 10.0; nobody outside the renumbered holds it
        d = dict(channel(4, "D"), number="10.0", lineups=["x"])
        chans2 = chans + [d]
        clash2 = lambda ids, start: self.run_js("return numberClashes(%s, %s, %s, 1, false);" % (json.dumps(ids), json.dumps(chans2), start))
        self.assertEqual(clash2([1], 10.04), ["10.0"])   # 10.04 saves as 10.0, which D holds
        # Round 28: a disabled channel is neither renumbered (onlyEnabled) nor a holder: no clash.
        self.assertEqual(self.run_js("return numberClashes([3, 1], %s, 30, 1, true);" % json.dumps(chans)), [])
        # Holders are checked per target: A (X) takes 10, B (Y) takes 11; an X-only holder of 11 is no clash for B.
        chans3 = [dict(channel(1, "A"), number="1", lineups=["x"]), dict(channel(2, "B"), number="2", lineups=["y"]),
                  dict(channel(3, "H"), number="11", lineups=["x"])]
        self.assertEqual(self.run_js("return numberClashes([1, 2], %s, 10, 1, false);" % json.dumps(chans3)), [])
        chans4 = chans3 + [dict(channel(4, "H2"), number="10", lineups=["x"])]
        self.assertEqual(self.run_js("return numberClashes([1, 2], %s, 10, 1, false);" % json.dumps(chans4)), ["10"])

    def test_number_clashes_targets_can_clash_with_each_other(self):
        # CR10: a step under 0.1 rounds two targets to the same saved number. The shown form is
        # fmtNumber's ("10.0" for 10.01, as in the holder case above), so that is what is asserted.
        def clash(ids, chans):
            return self.run_js("return numberClashes(%s, %s, 10, 0.01, false);" % (json.dumps(ids), json.dumps(chans)))

        same = [dict(channel(1, "A"), number="1", lineups=["x"]), dict(channel(2, "B"), number="2", lineups=["x"])]
        self.assertEqual(clash([1, 2], same), ["10.0"])
        apart = [dict(channel(1, "A"), number="1", lineups=["x"]), dict(channel(2, "B"), number="2", lineups=["y"])]
        self.assertEqual(clash([1, 2], apart), [])            # disjoint lineups never clash with each other
        three = same + [dict(channel(3, "C"), number="3", lineups=["x"])]
        self.assertEqual(clash([1, 2, 3], three), ["10.0"])
        # Round 22: a holder stored at 10.25 does not clash with a given 10.2 (exact tenths, not
        # rounded ones), while one stored at 10.20 does; fmtNumber keeps Python's -0.0 sign.
        holder = [dict(channel(1, "T", number=""), lineups=["main"]), dict(channel(2, "H", number="10.25"), lineups=["main"])]
        self.assertEqual(self.run_js("return numberClashes([1], %s, 10.2, 1, false);" % json.dumps(holder)), [])
        holder[1]["number"] = "10.20"
        self.assertEqual(self.run_js("return numberClashes([1], %s, 10.2, 1, false);" % json.dumps(holder)), ["10.2"])
        # Round 28: a disabled holder is sent by no lineup, and a disabled target's given number
        # cannot clash either (its place in the sequence still counts for the next target).
        holder[1]["enabled"] = False
        self.assertEqual(self.run_js("return numberClashes([1], %s, 10.2, 1, false);" % json.dumps(holder)), [])
        pair = [dict(channel(1, "T", number=""), lineups=["main"], enabled=False),
                dict(channel(2, "H", number="10"), lineups=["main"])]
        self.assertEqual(self.run_js("return numberClashes([1, 2], %s, 10, 1, false);" % json.dumps(pair)), [])
        # Round 29: a channel whose streams are all on switched-off providers is sent by no
        # lineup either: neither as a holder nor as a clash participant (sequence still advances).
        off_holder = [dict(channel(1, "T", number=""), lineups=["main"]),
                      dict(channel(2, "H", number="20", streams=[stream("p1", "21", provider_off=True)]),
                           lineups=["main"])]
        self.assertEqual(self.run_js("return numberClashes([1], %s, 20, 1, false);" % json.dumps(off_holder)), [])
        off_pair = [dict(channel(1, "T", number="", streams=[stream("p1", "11", provider_off=True)]),
                         lineups=["main"]),
                    dict(channel(2, "H", number="10"), lineups=["main"])]
        self.assertEqual(self.run_js("return numberClashes([1, 2], %s, 10, 1, false);" % json.dumps(off_pair)), [])
        self.assertEqual(self.run_js("return [fmtNumber(-0.04), fmtNumber(0.04), fmtNumber(-0.4)];"),
                         ["-0.0", "0.0", "-0.4"])   # reported once, not per target

    def test_number_formatting_rounds_half_even_like_the_server(self):
        # server.format_number ("%.1f") is round-half-even on the exact binary value: 10.25 ties to 10.2,
        # 10.75 ties to 10.8, and 10.35/10.15 follow their binary values rather than the decimal tie.
        got = self.run_js("return [10.25, 10.75, 10.35, 10.15, 10.04, 10].map(fmtNumber);")
        self.assertEqual(got, ["10.2", "10.8", "10.3", "10.2", "10.0", "10"])
        # A start of 10.25 saves as 10.2: it clashes with a holder of 10.2, not with one of 10.3.
        target = dict(channel(2, "B"), number="", lineups=["x"])
        for held_number, want in (("10.2", ["10.2"]), ("10.3", [])):
            holder = dict(channel(1, "A"), number=held_number, lineups=["x"])
            got = self.run_js("return numberClashes([2], %s, 10.25, 1, false);" % json.dumps([holder, target]))
            self.assertEqual(got, want)

    def test_number_clashes_accumulate_the_running_sum_like_the_server(self):
        # Round 10: the server saves number += step per target, not start + i * step. From 1.05 by
        # 0.1 the running values are 1.05, 1.1500000000000001, 1.2500000000000002, saved as
        # 1.1, 1.2, 1.3; start + 2 * step is exactly 1.25, which rounds half-even to 1.2, so a
        # holder of 1.3 clashes only under the running sum (and 1.2 still clashes, at target 2).
        targets = [dict(channel(i, chr(64 + i)), number="", lineups=["x"]) for i in (1, 2, 3)]
        for held_number, want in (("1.3", ["1.3"]), ("1.2", ["1.2"]), ("1.1", ["1.1"])):
            holder = dict(channel(4, "D"), number=held_number, lineups=["x"])
            got = self.run_js("return numberClashes([1, 2, 3], %s, 1.05, 0.1, false);"
                              % json.dumps(targets + [holder]))
            self.assertEqual(got, want, held_number)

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

    def test_existing_stream_moves_first(self):
        ch = channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11"), stream("p1", "12"))
        got = self.run_js("return planUseFirst('p1', %s, {});" % json.dumps([ch]))
        self.assertEqual(got["skipped"], [])
        self.assertEqual(len(got["changes"]), 1)
        c = got["changes"][0]
        self.assertEqual(c["was"], [{"provider": "p2", "stream_id": "21"}, {"provider": "p1", "stream_id": "11"},
                                    {"provider": "p1", "stream_id": "12"}])
        self.assertEqual(c["streams"], [{"provider": "p1", "stream_id": "11"}, {"provider": "p2", "stream_id": "21"},
                                        {"provider": "p1", "stream_id": "12"}])
        self.assertEqual(c["from"], {"provider": "p2", "stream_id": "21", "name": "Stream 21"})
        self.assertEqual(c["to"], {"provider": "p1", "stream_id": "11", "name": "Stream 11"})
        self.assertEqual([x["stream_id"] for x in c["choices"]], ["11", "12"])

    def test_station_match_is_added_first(self):
        ch = channel(2, "Cat Courtroom", stream("p1", "11"))
        matches = {"2": {"p2": [{"stream_id": "22", "name": "Cat Courtroom West"},
                                {"stream_id": "23", "name": "Cat Courtroom East"}]}}
        got = self.run_js("return planUseFirst('p2', %s, %s);" % (json.dumps([ch]), json.dumps(matches)))
        self.assertEqual(got["skipped"], [])
        c = got["changes"][0]
        self.assertEqual(c["was"], [{"provider": "p1", "stream_id": "11"}])
        self.assertEqual(c["streams"], [{"provider": "p2", "stream_id": "22"}, {"provider": "p1", "stream_id": "11"}])
        self.assertEqual(sorted(c["streams"][0].keys()), ["provider", "stream_id"])   # a new ref is exactly the ref
        self.assertEqual(c["to"], {"provider": "p2", "stream_id": "22", "name": "Cat Courtroom West"})
        self.assertEqual([x["stream_id"] for x in c["choices"]], ["22", "23"])
        self.assertEqual(c["from"], {"provider": "p1", "stream_id": "11", "name": "Stream 11"})

    def test_a_stored_duplicate_is_planned_once(self):
        # The same ref stored twice must not be sent twice (the server refuses a duplicated key).
        ch = channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11"), stream("p1", "11"))
        got = self.run_js("return planUseFirst('p1', %s, {});" % json.dumps([ch]))
        c = got["changes"][0]
        self.assertEqual(c["was"], [{"provider": "p2", "stream_id": "21"}, {"provider": "p1", "stream_id": "11"},
                                    {"provider": "p1", "stream_id": "11"}])
        self.assertEqual(c["streams"], [{"provider": "p1", "stream_id": "11"}, {"provider": "p2", "stream_id": "21"}])

    def test_an_enabled_duplicate_survives_a_disabled_copy(self):
        # Stored [p2/21, p1/11 disabled, p1/11 enabled]: the enabled copy is the playable one to move.
        ch = channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11", disabled=True), stream("p1", "11"))
        got = self.run_js("return planUseFirst('p1', %s, {});" % json.dumps([ch]))
        self.assertEqual(got["skipped"], [])
        c = got["changes"][0]
        self.assertEqual(c["streams"], [{"provider": "p1", "stream_id": "11"}, {"provider": "p2", "stream_id": "21"}])
        self.assertEqual(c["uniqRefs"], [{"provider": "p2", "stream_id": "21"}, {"provider": "p1", "stream_id": "11"}])

    def test_preview_picker_rebuilds_from_the_deduplicated_refs(self):
        src = read("pages", "channels.js")
        self.assertIn("(ch.uniqRefs || ch.was).filter", src)   # never the stored duplicates back in

    def test_a_match_the_channel_already_holds_is_not_added_again(self):
        # Streams changed since the view was read: the match is now a disabled stream on the channel.
        ch = channel(2, "Cat Courtroom", stream("p1", "11"), stream("p2", "22", disabled=True))
        matches = {"2": {"p2": [{"stream_id": "22", "name": "Cat Courtroom West"}]}}
        got = self.run_js("return planUseFirst('p2', %s, %s);" % (json.dumps([ch]), json.dumps(matches)))
        self.assertEqual(got, {"changes": [], "skipped": [{"id": 2, "name": "Cat Courtroom"}]})

    def test_no_match_is_skipped(self):
        ch = channel(3, "Otter Cooking", stream("p1", "13"))
        got = self.run_js("return planUseFirst('p2', %s, {});" % json.dumps([ch]))
        self.assertEqual(got, {"changes": [], "skipped": [{"id": 3, "name": "Otter Cooking"}]})

    def test_already_first_is_left_out(self):
        plain_first = channel(1, "Raccoon Network HD", stream("p1", "11"), stream("p2", "21"))
        disabled_before = channel(2, "Cat Courtroom", stream("p2", "22", disabled=True), stream("p1", "12"))
        for ch in (plain_first, disabled_before):
            got = self.run_js("return planUseFirst('p1', %s, {});" % json.dumps([ch]))
            self.assertEqual(got, {"changes": [], "skipped": []})

    def test_disabled_stream_is_not_moved(self):
        ch = channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11", disabled=True), stream("p1", "12"))
        got = self.run_js("return planUseFirst('p1', %s, {});" % json.dumps([ch]))
        c = got["changes"][0]
        self.assertEqual(c["to"]["stream_id"], "12")
        self.assertEqual(c["streams"], [{"provider": "p1", "stream_id": "12"}, {"provider": "p2", "stream_id": "21"},
                                        {"provider": "p1", "stream_id": "11", "disabled": True}])
        self.assertEqual(c["was"][1], {"provider": "p1", "stream_id": "11", "disabled": True})
        self.assertEqual([x["stream_id"] for x in c["choices"]], ["12"])
        only_disabled = channel(2, "Cat Courtroom", stream("p2", "22"), stream("p1", "13", disabled=True))
        got = self.run_js("return planUseFirst('p1', %s, {});" % json.dumps([only_disabled]))
        self.assertEqual(got, {"changes": [], "skipped": [{"id": 2, "name": "Cat Courtroom"}]})

    def test_grid_cell_states(self):
        providers = PROVIDERS + [{"id": "p3", "name": "Gamma TV"}]
        ch = channel(1, "Raccoon Network HD", stream("p1", "11", name="Cats & Dogs <HD>"))
        entry = {"key": "ch:1", "channel": ch, "row": None, "reason": ""}
        matches = {"1": {"p2": [{"stream_id": "22", "name": "Cat West"}]}}
        html = self.run_js("return gridRowHtml(%s, %s, %s);" % (json.dumps(entry), json.dumps(providers), json.dumps(matches)))
        self.assertEqual(html.count('<td class="grid-cell'), 3)
        self.assertLess(html.index('data-provider="p1"'), html.index('data-provider="p2"'))
        self.assertIn("data-grid-first", html)
        self.assertIn('data-stream="11"', html)
        self.assertIn("Cats &amp; Dogs &lt;HD&gt;", html)
        self.assertNotIn("<HD>", html)
        self.assertIn("data-grid-add", html)
        self.assertIn('data-stream="22"', html)
        self.assertIn(">+</button>", html)
        self.assertIn('class="grid-cell empty"', html)
        self.assertIn(">-</span>", html)
        disabled_ch = channel(1, "Raccoon Network HD", stream("p2", "21", disabled=True))
        html = self.run_js("return gridRowHtml(%s, %s, {});" % (
            json.dumps({"key": "ch:1", "channel": disabled_ch, "row": None, "reason": ""}), json.dumps(providers)))
        self.assertEqual(html.count('<td class="grid-cell'), 3)
        self.assertNotIn("data-grid-first", html)   # a disabled-only provider reads as empty, never as a match
        self.assertNotIn("data-grid-add", html)
        self.assertIn(">-</span>", html)
        # Round 22: with a station match present the disabled-only provider still gets no "+"
        # (the channel already holds a stream from that provider, disabled or not).
        html = self.run_js("return gridRowHtml(%s, %s, %s);" % (
            json.dumps({"key": "ch:1", "channel": disabled_ch, "row": None, "reason": ""}), json.dumps(providers),
            json.dumps({"1": {"p2": [{"stream_id": "22", "name": "Cat West"}]}})))
        self.assertNotIn("data-grid-add", html)
        self.assertIn(">-</span>", html)

    def test_grid_first_marking_follows_the_first_playable_stream(self):
        # p1 has a live stream too, but p2's plays first: only p2's cell is marked first.
        ch = channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11"))
        html = self.run_js("return gridRowHtml(%s, %s, {});"
                           % (json.dumps({"key": "ch:1", "channel": ch, "row": None, "reason": ""}), json.dumps(PROVIDERS)))
        self.assertEqual(re.findall(r'<td class="grid-cell([^"]*)"><button[^>]*data-provider="([^"]+)"', html),
                         [("", "p1"), (" first", "p2")])
        # Round 22: the first stored stream cannot play (disabled): the mark follows the first
        # playable one, not list[0] (a disabled-only provider cell is a dash, not first).
        ch = channel(1, "Raccoon Network HD", stream("p2", "21", disabled=True), stream("p1", "11"))
        html = self.run_js("return gridRowHtml(%s, %s, {});"
                           % (json.dumps({"key": "ch:1", "channel": ch, "row": None, "reason": ""}), json.dumps(PROVIDERS)))
        self.assertEqual(re.findall(r'<td class="grid-cell([^"]*)"><button[^>]*data-provider="([^"]+)"', html),
                         [(" first", "p1")])

    def test_grid_cell_names_how_many_live_streams_the_provider_has(self):
        ch = channel(1, "Raccoon Network HD", stream("p1", "11"), stream("p1", "12"), stream("p2", "21"))
        html = self.run_js("return gridRowHtml(%s, %s, {});"
                           % (json.dumps({"key": "ch:1", "channel": ch, "row": None, "reason": ""}), json.dumps(PROVIDERS)))
        self.assertIn('data-pop-sub="Alpha TV · 2 streams"', html)
        self.assertIn('data-pop-sub="Beta IPTV"', html)

    def test_grid_row_for_a_game_channel_is_one_dash_per_provider(self):
        providers = PROVIDERS + [{"id": "p3", "name": "Gamma TV"}]
        entry = {"key": "main:coax-game-6000", "channel": None,
                 "row": view_row("main", 6000, "6000", "Ferrets at Badgers", game=True), "reason": ""}
        html = self.run_js("return gridRowHtml(%s, %s, {});" % (json.dumps(entry), json.dumps(providers)))
        dash = '<td class="grid-cell empty"><span class="faint grid-dash">-</span></td>'
        self.assertEqual(html, dash * 3)
        self.assertNotIn("data-grid-first", html)
        self.assertNotIn("data-grid-add", html)

    def test_plan_from_null_when_no_stream_can_play_and_a_match_is_added_first(self):
        ch = channel(6, "Mole Mysteries", stream("p1", "16", disabled=True), stream("p1", "17", missing=True))
        got = self.run_js("return planUseFirst('p2', %s, %s);"
                          % (json.dumps([ch]), json.dumps({"6": {"p2": [{"stream_id": "26", "name": "Mole West"}]}})))
        self.assertEqual(got["skipped"], [])
        self.assertEqual(len(got["changes"]), 1)
        c = got["changes"][0]
        self.assertIsNone(c["from"])   # nothing on the channel can play yet
        self.assertEqual(c["was"], [{"provider": "p1", "stream_id": "16", "disabled": True},
                                    {"provider": "p1", "stream_id": "17"}])
        self.assertEqual(c["streams"], [{"provider": "p2", "stream_id": "26"},
                                        {"provider": "p1", "stream_id": "16", "disabled": True},
                                        {"provider": "p1", "stream_id": "17"}])
        self.assertEqual(c["to"], {"provider": "p2", "stream_id": "26", "name": "Mole West"})

    def test_plan_dedupes_a_channel_passed_twice(self):
        moving = channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11"))
        got = self.run_js("return planUseFirst('p1', %s, {});" % json.dumps([moving, moving]))
        self.assertEqual([c["id"] for c in got["changes"]], [1])
        self.assertEqual(got["skipped"], [])
        skipped = channel(3, "Otter Cooking", stream("p1", "13"))
        got = self.run_js("return planUseFirst('p2', %s, {});" % json.dumps([skipped, skipped]))
        self.assertEqual(got, {"changes": [], "skipped": [{"id": 3, "name": "Otter Cooking"}]})

    def test_plan_missing_only_provider_is_skipped_and_a_missing_ref_stays_put(self):
        only_missing = channel(7, "Newt Documentaries", stream("p1", "17"), stream("p2", "27", missing=True))
        got = self.run_js("return planUseFirst('p2', %s, {});" % json.dumps([only_missing]))
        self.assertEqual(got, {"changes": [], "skipped": [{"id": 7, "name": "Newt Documentaries"}]})
        # Another stream moving first leaves the vanished ref in was/streams exactly as it was.
        moving = channel(8, "Frog Sports", stream("p2", "28", missing=True), stream("p1", "18"), stream("p2", "29"))
        got = self.run_js("return planUseFirst('p2', %s, {});" % json.dumps([moving]))
        self.assertEqual(got["skipped"], [])
        c = got["changes"][0]
        self.assertEqual(c["from"], {"provider": "p1", "stream_id": "18", "name": "Stream 18"})
        self.assertEqual(c["was"], [{"provider": "p2", "stream_id": "28"}, {"provider": "p1", "stream_id": "18"},
                                    {"provider": "p2", "stream_id": "29"}])
        self.assertEqual(c["streams"], [{"provider": "p2", "stream_id": "29"}, {"provider": "p2", "stream_id": "28"},
                                        {"provider": "p1", "stream_id": "18"}])

    def test_phone_ch_wrap_rule_comes_after_the_desktop_one(self):
        css = read("app.css")
        self.assertLess(css.index(".ch-wrap { max-height: calc(100vh - 300px); }"),
                        css.rindex(".ch-wrap { max-height: none; overflow: visible; }"))

    def test_ppill_wraps_a_long_provider_name(self):
        # CR9: a long provider name wraps inside the pill instead of overflowing its row.
        rule = re.search(r"\.ppill \{[^}]*\}", read("app.css")).group(0)
        self.assertIn("max-width: 100%", rule)
        self.assertIn("overflow-wrap: anywhere", rule)
        self.assertNotIn("white-space: nowrap", rule)

    def test_open_catalog_makes_the_page_behind_it_inert(self):
        # While the catalog panel is modal the page head, the Base URL callout, the counters and the
        # channels card are inert; only the panel itself stays live.
        src = read("pages", "channels.js")
        self.assertGreaterEqual(src.count("inert"), 5)
        self.assertGreaterEqual(src.count('S.cat.open ? "inert" : ""'), 3)


def grab(name):
    """One top-level function or const of channels.js, as written."""
    src = read("pages", "channels.js")
    pat = r"^(?:async )?function %s\(.*?^}\n" % name if not name.startswith("const ") else r"^%s = .*?;\n" % re.escape(name)
    return re.search(pat, src, re.S | re.M).group(0)


@unittest.skipUnless(NODE, "node is not installed")
class ChannelsPageTests(unittest.TestCase):
    """channels.js functions, taken from the file, against fake rows and a fake page state."""

    def run_js(self, setup, body):
        # Round 10 fold-in: streamSig is one shared helper in channels.js (orderList's sigOf alias
        # and sidePanel both call it), so every grabbed-channels.js harness carries it; it resolves
        # refKey from the setup's own stub/grab at call time.
        script = """
globalThis.CSS = { escape: (s) => String(s) };
const document = { activeElement: null, addEventListener() {} };
%s
%s
%s
%s
const out = (() => { %s })();
console.log(JSON.stringify(out));
""" % (plain(read("selection.js")), plain(read("pages", "lineupview.js")), grab("const streamSig"), setup, body)
        out = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
        if out.returncode:
            raise AssertionError(out.stderr)
        return json.loads(out.stdout)

    def run_js_async(self, setup, body):
        """Like run_js, but the body is awaited (for an async grabbed function and a tick after it)."""
        # streamSig rides along here too (see run_js).
        script = """
globalThis.CSS = { escape: (s) => String(s) };
const document = { activeElement: null, addEventListener() {} };
%s
%s
%s
%s
(async () => { %s })().then((out) => console.log(JSON.stringify(out)),
  (e) => { console.error(e && e.stack || e); process.exitCode = 1; });
""" % (plain(read("selection.js")), plain(read("pages", "lineupview.js")), grab("const streamSig"), setup, body)
        out = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30)
        if out.returncode:
            raise AssertionError(out.stderr)
        return json.loads(out.stdout)

    # A body whose rows are rebuilt on every innerHTML write (new elements, focus lost), like a browser's.
    FAKE_DOM = """
const log = { writes: 0, focused: null, selection: null };
const control = (key, id, attr, value) => ({ key, id, attr, value, defaultValue: value, selectionStart: null, selectionEnd: null,
  hasAttribute: (n) => n === attr, getAttribute: (n) => (n === attr ? "" : null),
  closest: (sel) => (sel === "tr[data-key]" ? { dataset: { key, id } } : null),
  focus() { log.focused = this; }, setSelectionRange(a, b) { log.selection = [a, b]; } });
const body = {
  els: [],
  set innerHTML(html) { log.writes++; this.html = html;
    this.els = [...html.matchAll(/data-id="([^"]*)" data-key="([^"]*)"[^>]*>.*?value="([^"]*)"/g)].map(([, i, k, v]) => control(k, i, "data-num", v)); },
  get innerHTML() { return this.html; },
  contains: (el) => body.els.includes(el),
  querySelector(sel) {
    const byKey = sel.match(/data-key="([^"]*)"/), byId = sel.match(/data-id="([^"]*)"/);
    return byKey ? this.els.find((e) => e.key === byKey[1]) || null
                 : byId ? this.els.find((e) => e.id === byId[1]) || null : null;
  },
};
let S = {};
let rowDrag = false;
const row = (key, id, number) => `<tr data-id="${id}" data-key="${key}"><td><input data-num value="${number}"></td></tr>`;
"""

    def test_a_view_read_keeps_the_number_being_typed_and_its_focus(self):
        got = self.run_js(self.FAKE_DOM + grab("paintRows"), """
paintRows(body, row("main:coax-1", "1", "1") + row("main:coax-2", "2", "2"));
const typing = body.els[1];
typing.value = "25"; typing.selectionStart = 2; typing.selectionEnd = 2;
document.activeElement = typing;
// The view read lands: another row changed, this one did not.
paintRows(body, row("main:coax-1", "1", "7") + row("main:coax-2", "2", "2"));
const now = body.els[1];
const after = [log.writes, now !== typing, log.focused === now, now.value, log.selection];
// The same rows again: nothing is rewritten.
document.activeElement = now;
paintRows(body, row("main:coax-1", "1", "7") + row("main:coax-2", "2", "2"));
after.push(log.writes);
// A row drag in progress holds the redraw and marks it owed.
rowDrag = true;
paintRows(body, row("main:coax-2", "2", "2") + row("main:coax-1", "1", "7"));
after.push(log.writes, S.repaint === true);
return after;""")
        self.assertEqual(got, [2, True, True, "25", [2, 2], 2, 2, True])

    def test_first_view_arrival_keeps_the_typed_number_by_channel_id(self):
        got = self.run_js(self.FAKE_DOM + grab("paintRows"), """
paintRows(body, row("ch:1", "1", "1") + row("ch:2", "2", "2"));
const typing = body.els[1];
typing.value = "38"; typing.selectionStart = 2; typing.selectionEnd = 2;
document.activeElement = typing;
// The view arrives: rows are re-keyed <lineup>:coax-<id>, this channel's number is still the server's "2".
paintRows(body, row("main:coax-1", "1", "1") + row("main:coax-2", "2", "2"));
const now = body.els[1];
const after = [now !== typing, log.focused === now, now.value, log.selection];
// Twins: the focused second row of one channel lands on the first twin in DOM order.
// (Set the twins up first, then re-key them on arrival so the id fallback, not the key lookup, is what lands it.)
paintRows(body, row("kids:coax-1", "1", "101") + row("main:coax-1", "1", "9"));
document.activeElement = body.els[1]; body.els[1].value = "38"; body.els[1].selectionStart = 2; body.els[1].selectionEnd = 2;
paintRows(body, row("main2:coax-1", "1", "101") + row("kids2:coax-1", "1", "9"));
after.push(body.els[0].id, log.focused === body.els[0], body.els[0].value);
return after;""")
        self.assertEqual(got, [True, True, "38", [2, 2], "1", True, "38"])

    def test_counters_count_the_tab_and_review_goes_to_the_tab_that_holds_it(self):
        setup = "\n".join([grab("scope"), grab("showReview"), grab("counters"), grab("pendingCheckedCount"), """
const VIEW = %s, CHANNELS = %s;
const S = { view: VIEW, tab: "dvr", lineup: "", group: "", filter: "all", channels: CHANNELS,
  pending: new Map([[4, { guide: { cands: [{ station_id: "1" }], checked: false }, backups: [] }]]) };
const inScope = () => true, hasGuide = () => false;   // liveBackups is lineupview.js's own (Round 31)
const hasSuggestions = (c) => S.pending.has(c.id);
""" % (json.dumps(VIEW), json.dumps(CHANNELS))])
        got = self.run_js(setup, """
const dvr = counters();
showReview();
const off = counters();
return [dvr.total, dvr.review, S.tab, S.filter, off.total, off.review];""")
        # The DVR tab has Cat Courtroom and Raccoon (twice, counted once), nothing to review; the review is on Off.
        self.assertEqual(got, [2, 0, "off", "review", 2, 1])

    def test_normalize_filters_follows_a_review_suggestion_to_its_tab(self):
        # The view refresh moved the last suggestion to the Off tab: normalizeFilters asks showReview,
        # which switches tab, instead of dropping the review filter to All on the empty DVR tab.
        # Real scope/showReview/normalizeFilters (tabChannels/tabWith come from lineupview.js); only the
        # leaf offOnly is stubbed (grab cannot take its multi-line const arrow whole).
        setup = "\n".join([grab("const hasSuggestions"), grab("const inScope"), grab("lineupsOf"),
                           grab("scope"), grab("showReview"), grab("normalizeFilters")]) + """
const offOnly = () => false;
const ch4 = { id: 4, name: "Llama Weather", number: "4", group: "", lineups: ["main"], streams: [{ provider: "p1", stream_id: "14" }] };
const view = { rows: [], not_sent: { "4": "off" }, others: [], lineups: [] };
let S = { view, channels: [ch4], lineups: [{ id: "main" }], providers: [], offLineups: new Set(),
  pending: new Map([[4, { guide: { cands: [{ station_id: "1" }] }, backups: [] }]]),
  filter: "review", tab: "dvr", lineup: "", group: "", q: "", sort: "manual" };
"""
        got = self.run_js(setup, """
normalizeFilters();
const followed = [S.tab, S.filter];
S.pending = new Map(); S.tab = "dvr"; S.filter = "review";
normalizeFilters();
return [...followed, S.tab, S.filter];""")
        self.assertEqual(got, ["off", "review", "dvr", "all"])

    def test_selection_is_pruned_to_the_tab_on_screen(self):
        setup = "\n".join([grab(n) for n in ("othersTab", "pruneForTab", "pruneSelection", "syncSelectionBar",
                                             "selectionBarVisible", "selectionBar")]) + """
const bar = { firstChild: { textContent: "" }, remove() { this.removed = true; } };
const $ = (sel) => (sel.includes("selection-bar") ? bar : null);
const root = {};
const icon = () => "";
const S = { tab: "dvr", view: {}, selected: new Set([1, 2]), channels: [{ id: 1 }, { id: 2 }, { id: 3 }] };
"""
        got = self.run_js(setup, """
const seen = [];
pruneForTab([{ id: 1 }, { id: 2 }]); seen.push([...S.selected]);          // first paint on DVR
S.tab = "events"; pruneForTab([{ id: 3 }]); seen.push([...S.selected]);   // tab switch: pruned to the new tab
S.tab = "dvr"; S.selected = new Set([1, 2]); pruneForTab([{ id: 1 }, { id: 2 }]); seen.push([...S.selected]);
S.tab = "events"; pruneForTab([{ id: 3 }]); seen.push([...S.selected]);   // and back: pruned again
S.tab = "dvr"; pruneForTab([{ id: 1 }]); pruneForTab([{ id: 3 }]); seen.push([...S.selected]);  // same-tab filter: pruned to visible
return seen;""")
        self.assertEqual(got, [[1, 2], [], [1, 2], [], []])
        self.assertIn("!!S.selected.size && !othersTab()", read("pages", "channels.js"))

    def test_an_other_tuners_detour_clears_the_selection(self):
        setup = "\n".join([grab(n) for n in ("othersTab", "pruneForTab", "pruneSelection", "syncSelectionBar",
                                              "selectionBarVisible", "selectionBar")]) + """
const bar = { firstChild: { textContent: "" }, remove() { this.removed = true; } };
const $ = (sel) => (sel.includes("selection-bar") ? bar : null);
const root = {};
const icon = () => "";
const S = { tab: "events", view: {}, selected: new Set([1, 2]), channels: [{ id: 1 }, { id: 2 }, { id: 3 }] };
"""
        got = self.run_js(setup, """
const seen = [];
pruneForTab([{ id: 1 }, { id: 2 }]); seen.push([...S.selected]);          // selection made on Events
S.tab = "others"; pruneForTab([]); seen.push([...S.selected]);           // detour: no coax channels there
S.tab = "events"; pruneForTab([{ id: 2 }]); seen.push([...S.selected]);    // back: still cleared, not resurrected
S.selected = new Set([2]); pruneForTab([{ id: 2 }]); seen.push([...S.selected]);
return seen;""")
        self.assertEqual(got, [[1, 2], [], [], [2]])
        self.assertNotIn("pruneOthersTab", read("pages", "channels.js"))

    def test_automatch_with_explicit_ids_runs_on_those_channels(self):
        setup = """
const calls = [];
const api = { automatchStart: (ids) => { calls.push(ids); } };
const toast = () => {};
const watchAutoMatch = () => {};
const shownUnder = () => "";
const visibleChannels = () => [{ id: 7 }];
let S = { tab: "dvr", view: {}, selected: new Set([9]) };
""" + grab("othersTab") + grab("autoMatch")
        got = self.run_js(setup, """
autoMatch([3, 4]); autoMatch();
S.selected.clear(); autoMatch();
S.tab = "others"; autoMatch([5]);   // the Other tuners guard still comes first, explicit ids or not
return calls;""")
        self.assertEqual(got, [[3, 4], [9], [7]])

    def test_auto_number_before_the_view_loads_treats_a_start_number_lineup_as_positional(self):
        # No view yet (S.view is null): the lineup's own start_number marks it positional from the loaded
        # lineup settings, so a stored number in it (channel 1's 40) cannot clash with the 40 being given.
        chans = [{"id": 1, "number": "40", "lineups": ["main"]}, {"id": 3, "number": "", "lineups": ["main"]}]
        setup = """
const calls = [];
const channels = %s;
const okBtn = { onclick: null };
const stubs = { "#anLineup": { value: "" }, "#anShared": { textContent: "" }, "#anStart": { value: "40" },
  "#anStep": { value: "1" }, "#anOnly": { checked: false }, "[data-ok]": okBtn };
const $ = (sel) => stubs[sel];
const openModal = () => ({ el: { addEventListener() {} }, close() { this.closed = true; } });
const switchHtml = () => "";
const icon = () => "";
const esc = String;
const busy = async (b, fn) => { await fn(); };
const shownUnder = () => "";
const sorter = () => () => 0;
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const api = { autonumber: async (b) => { calls.push(["autonumber", b]); return { numbers: { 3: "40" } }; } };
const visibleChannels = () => channels;
const lineupsOf = (c) => c.lineups || [];
const chById = (id) => channels.find((c) => c.id === id);
const renderRows = () => {}, loadView = () => {};
let S = { selected: new Set([3]), view: null, lineup: "", filter: "all", q: "",
  lineups: [{ id: "main", start_number: 500, channels: [1, 2, 3] }], channels, offLineups: new Set(), pending: new Map() };
""" % json.dumps(chans) + grab("positionalLineups") + grab("autoNumberNear") + grab("autoNumberModal")
        got = self.run_js_async(setup, """
autoNumberModal();
await okBtn.onclick({ currentTarget: okBtn });
return calls;""")
        self.assertEqual([c for c in got if c[0] == "autonumber"],
                         [["autonumber", {"start": 40, "step": 1, "ids": [3], "only_enabled": False}]])
        self.assertEqual([c for c in got if c[0] == "toast" and c[1] == "Numbers clash"], [])

    def test_auto_number_renumbers_the_selection_captured_when_the_modal_opened(self):
        # Round 10: openedSel is pickIds() at open; a view arriving meanwhile prunes S.selected
        # (id 3 below), but note() and submit still use the captured scope [1, 3], not [1].
        chans = [{"id": 1, "number": "", "lineups": ["main"]}, {"id": 3, "number": "", "lineups": ["main"]}]
        setup = """
const calls = [];
const channels = %s;
const okBtn = { onclick: null };
const stubs = { "#anLineup": { value: "" }, "#anShared": { textContent: "" }, "#anStart": { value: "10" },
  "#anStep": { value: "1" }, "#anOnly": { checked: false }, "[data-ok]": okBtn };
const $ = (sel) => stubs[sel];
const openModal = () => ({ el: { addEventListener() {} }, close() { this.closed = true; } });
const switchHtml = () => "";
const icon = () => "";
const esc = String;
const busy = async (b, fn) => { await fn(); };
const shownUnder = () => "";
const sorter = () => () => 0;
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const api = { autonumber: async (b) => { calls.push(["autonumber", b]); return { numbers: {} }; } };
const visibleChannels = () => channels;
const lineupsOf = (c) => c.lineups || [];
const chById = (id) => channels.find((c) => c.id === id);
const renderRows = () => {}, loadView = () => {};
let S = { selected: new Set([1, 3]), view: null, lineup: "", filter: "all", q: "",
  lineups: [{ id: "main", channels: [1, 3] }], channels, offLineups: new Set(), pending: new Map() };
""" % json.dumps(chans) + grab("positionalLineups") + grab("autoNumberNear") + grab("autoNumberModal")
        got = self.run_js_async(setup, """
autoNumberModal();
const sharedAtOpen = stubs["#anShared"].textContent;
S.selected.delete(3);
stubs["#anLineup"].onchange();
const sharedAfterPrune = stubs["#anShared"].textContent;
await okBtn.onclick({ currentTarget: okBtn });
return [[sharedAtOpen, sharedAfterPrune], calls];""")
        self.assertEqual(got[0], ["2 channels.", "2 channels."])
        self.assertEqual([c for c in got[1] if c[0] == "autonumber"],
                         [["autonumber", {"start": 10, "step": 1, "ids": [1, 3], "only_enabled": False}]])
        self.assertEqual([c for c in got[1] if c[0] == "toast" and c[1] == "Nothing to renumber"], [])

    def test_auto_number_cancel_during_the_fresh_read_sends_nothing(self):
        # Rounds 27/36: Renumber refreshes the channel records before its clash check (the slow
        # lineup-view read is no longer awaited). Cancel/Escape closing the dialog during that
        # wait (m.closed) stops the write entirely.
        chans = [{"id": 1, "number": "40", "lineups": ["main"]}, {"id": 3, "number": "", "lineups": ["main"]}]
        setup = """
const calls = [];
const channels = %s;
const okBtn = { onclick: null };
let modal = null, releaseChannels = null;
const stubs = { "#anLineup": { value: "" }, "#anShared": { textContent: "" }, "#anStart": { value: "50" },
  "#anStep": { value: "1" }, "#anOnly": { checked: false }, "[data-ok]": okBtn };
const $ = (sel) => stubs[sel];
const openModal = () => { modal = { el: { addEventListener() {} }, close() { this.closed = true; } }; return modal; };
const switchHtml = () => "";
const icon = () => "";
const esc = String;
const busy = async (b, fn) => { await fn(); };
const shownUnder = () => "";
const sorter = () => () => 0;
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const api = { autonumber: async (b) => { calls.push(["autonumber", b]); return { numbers: {} }; },
  listChannels: () => new Promise((r) => { releaseChannels = r; }) };
const visibleChannels = () => channels;
const lineupsOf = (c) => c.lineups || [];
const chById = (id) => channels.find((c) => c.id === id);
const renderRows = () => {};
const loadView = () => {};
let S = { selected: new Set([3]), view: null, lineup: "", filter: "all", q: "",
  lineups: [{ id: "main", channels: [1, 3] }], channels, offLineups: new Set(), pending: new Map() };
""" % json.dumps(chans) + grab("positionalLineups") + grab("autoNumberNear") + grab("autoNumberModal")
        got = self.run_js_async(setup, """
autoNumberModal();
const pending = okBtn.onclick({ currentTarget: okBtn });
modal.close();
releaseChannels(channels);
await pending;
return calls;""")
        self.assertEqual(got, [])

    def test_auto_number_expired_game_row_does_not_block_the_save(self):
        # Round 37: a cached game row in the (stale) view is advisory only: the renumber is sent
        # and the server, checking live games under its lock, has the final word.
        chans = [{"id": 1, "number": "40", "lineups": ["main"]}, {"id": 3, "number": "", "lineups": ["main"]}]
        setup = """
const calls = [];
const channels = %s;
const okBtn = { onclick: null };
const stubs = { "#anLineup": { value: "" }, "#anShared": { textContent: "" }, "#anStart": { value: "6000" },
  "#anStep": { value: "1" }, "#anOnly": { checked: false }, "[data-ok]": okBtn };
const $ = (sel) => stubs[sel];
const openModal = () => ({ el: { addEventListener() {} }, close() { this.closed = true; } });
const switchHtml = () => "";
const icon = () => "";
const esc = String;
const busy = async (b, fn) => { await fn(); };
const shownUnder = () => "";
const sorter = () => () => 0;
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const api = { autonumber: async (b) => { calls.push(["autonumber", b]); return { numbers: { 3: "6000" } }; },
              listChannels: async () => channels };
const visibleChannels = () => channels;
const lineupsOf = (c) => c.lineups || [];
const chById = (id) => channels.find((c) => c.id === id);
const renderRows = () => {}, loadView = () => {};
let S = { selected: new Set([3]), lineup: "", filter: "all", q: "", tab: "dvr",
  view: { rows: [{ key: "main:coax-game-6000", lineup: "main", channel: null, game: true,
                   number: "6000", name: "Expired Game", station: "", diff: [] }] },
  lineups: [{ id: "main", channels: [1, 3] }], channels, offLineups: new Set(), pending: new Map() };
""" % json.dumps(chans) + grab("positionalLineups") + grab("autoNumberNear") + grab("autoNumberModal")
        got = self.run_js_async(setup, """
autoNumberModal();
await okBtn.onclick({ currentTarget: okBtn });
return calls.filter((c) => c[0] === "autonumber");""")
        self.assertEqual(got, [["autonumber", {"start": 6000, "step": 1, "ids": [3], "only_enabled": False}]])

    def test_positional_lineups_treats_an_unreported_tv_lineup_as_unknown(self):
        # Round 42: while the lineup view has not reported a TV lineup's numbering, the
        # local clash check must not treat it as sending stored numbers (the server
        # decides at save time); once reported (even unreadable, note ""), it is known.
        setup = """
let S = { view: null, lineups: [{ id: "main", number_lineup: "tv1" }], offLineups: new Set() };
""" + grab("positionalLineups")
        got = self.run_js(setup, """
const unknown = positionalLineups().has("main");
S.view = { lineups: [{ id: "main", number_note: "" }] };
const unread = positionalLineups().has("main");
S.view.lineups[0].number_note = "Cable Town";
const known = positionalLineups().has("main");
return [unknown, unread, known];""")
        self.assertEqual(got, [True, False, True])

    def test_auto_number_uses_refreshed_lineup_settings(self):
        # Round 40: another browser gave the lineup a start number while this dialog was open:
        # the refreshed settings (positional) stop the stale holder at 20 blocking the save.
        chans = [{"id": 1, "number": "20", "lineups": ["main"]}, {"id": 3, "number": "", "lineups": ["main"]}]
        setup = """
const calls = [];
const channels = %s;
const okBtn = { onclick: null };
const stubs = { "#anLineup": { value: "" }, "#anShared": { textContent: "" }, "#anStart": { value: "20" },
  "#anStep": { value: "1" }, "#anOnly": { checked: false }, "[data-ok]": okBtn };
const $ = (sel) => stubs[sel];
const openModal = () => ({ el: { addEventListener() {} }, close() { this.closed = true; } });
const switchHtml = () => "";
const icon = () => "";
const esc = String;
const busy = async (b, fn) => { await fn(); };
const shownUnder = () => "";
const sorter = () => () => 0;
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const api = { autonumber: async (b) => { calls.push(["autonumber", b]); return { numbers: { 3: "20" } }; },
              listChannels: async () => channels };
const loadLineups = async () => [{ id: "main", name: "Main", channels: [1, 3], start_number: 100, enabled: true }];
const visibleChannels = () => channels;
const lineupsOf = (c) => c.lineups || [];
const chById = (id) => channels.find((c) => c.id === id);
const renderRows = () => {}, loadView = () => {};
let S = { selected: new Set([3]), lineup: "", filter: "all", q: "", tab: "dvr", view: null,
  lineups: [{ id: "main", channels: [1, 3] }], channels, offLineups: new Set(), pending: new Map() };
""" % json.dumps(chans) + grab("setLineups") + grab("positionalLineups") + grab("autoNumberNear") + grab("autoNumberModal")
        got = self.run_js_async(setup, """
autoNumberModal();
await okBtn.onclick({ currentTarget: okBtn });
return [S.lineups[0].start_number, calls.filter((c) => c[0] === "autonumber")];""")
        self.assertEqual(got, [100, [["autonumber", {"start": 20, "step": 1, "ids": [3], "only_enabled": False}]]])

    def test_delete_selected_removes_the_captured_ids_even_if_the_selection_was_pruned(self):
        # Round 10: bulkDelete resolves after a view arriving meanwhile pruned S.selected (the stub
        # deletes id 1 during the await); cleanup filters S.channels by the captured ids, so
        # channel 1 still goes (the live-selection filter would have kept it).
        setup = """
const calls = [];
const confirmDialog = async () => true;
const api = { bulkDelete: async (ids) => { calls.push(["bulkDelete", [...ids]]); S.selected.delete(1); } };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const renderFrame = () => calls.push(["renderFrame"]);
const loadView = () => calls.push(["loadView"]);
let S = { selected: new Set([1]), channels: [{ id: 1 }, { id: 2 }],
          pending: new Map([[1, {}], [2, {}]]) };
""" + grab("deleteSelected")
        got = self.run_js_async(setup, """
await deleteSelected();
return [S.channels.map((c) => c.id), [...S.pending.keys()], [...S.selected], calls];""")
        self.assertEqual(got[0], [2])
        self.assertEqual(got[1], [2])
        self.assertEqual(got[2], [])
        self.assertEqual(got[3][0], ["bulkDelete", [1]])

    def test_selection_bar_offers_use_provider_first_and_automatch(self):
        src = read("pages", "channels.js")
        self.assertIn('id="useFirstSel" data-use-first', src)
        self.assertIn('data-act="automatch">Auto-match</button>', src.split("function selectionBar()")[1].split("function selectionBarVisible")[0])
        # Both Auto-match buttons (page head and selection bar) are disabled while a run is in progress.
        self.assertEqual(src.count("$$('[data-act=\"automatch\"]', root)"), 2)

    def test_clear_filters_also_goes_back_to_the_dvr_tab(self):
        got = self.run_js("let S = { filter: 'review', q: 'cat', lineup: 'main', group: 'News', tab: 'off', selected: new Set([7]) };\n"
                          + grab("clearFilters"), "clearFilters(); return [S.filter, S.q, S.lineup, S.group, S.tab, [...S.selected]];")
        self.assertEqual(got, ["all", "", "", "", "dvr", [7]])
        self.assertIn('data-act="clear-filters"', read("pages", "channels.js").split("No other tuners")[1].split("\n")[0])

    def test_other_tuners_tab_shows_its_own_empty_state_with_no_coax_channels(self):
        # Round 29: with no coax channels at all, Other tuners shows its tuner-specific empty
        # state, not the "No channels yet" setup branch.
        setup = """
const root = {};
const body = { innerHTML: "" }, empty = { innerHTML: "" };
const $ = (sel) => sel === "#chBody" ? body : sel === "#chEmpty" ? empty : null;
const $$ = () => [];
const visibleEntries = () => [];
const pruneForTab = () => {}, paintRows = () => {};
const icon = () => "";
const emptyState = (o) => o.title;
let S = { channels: [], providers: [], view: { checked: true }, tab: "others", selected: new Set() };
""" + grab("othersTab") + grab("renderRows")
        got = self.run_js(setup, """
renderRows();
const onOthers = empty.innerHTML;
S.tab = "dvr";
renderRows();
return [onOthers, empty.innerHTML];""")
        self.assertEqual(got, ["No other tuners", "No channels yet"])

    def test_other_tuners_tab_hides_the_toolbar(self):
        got = self.run_js(grab("othersTab") + "\nlet S = { view: {}, tab: 'dvr' };", "const a = othersTab(); S.tab = 'others'; const b = othersTab(); S.view = null; return [a, b, othersTab()];")
        self.assertEqual(got, [False, True, False])
        # The toolbar is always in the frame (its handlers stay bound) and hidden on Other tuners: the frame
        # conditional paints it hidden, and renderView toggles it on a tab click, which rebuilds no frame.
        src = read("pages", "channels.js")
        self.assertIn('<div class="toolbar" ${othersTab() ? \'style="display:none"\' : ""}>', src)
        self.assertIn('tb.style.display = othersTab() ? "none" : ""', src)

    def test_other_tuners_tab_hides_both_select_all_boxes_in_the_frame(self):
        # Round 10: real renderFrameInner (grabbed) with only its leaf html helpers and wire/render
        # stubs; checkHtml echoes its attrs so the boxes are visible in the output. On Others the
        # phone select-all row is absent and the header checkbox cell is empty; on DVR both show.
        setup = """
const root = { _html: "", set innerHTML(v) { this._html = v; }, get innerHTML() { return this._html; } };
const esc = String;
const icon = () => "";
const checkHtml = (checked, attrs = "") => `<input type="checkbox" ${attrs}>`;
const counters = () => ({});
const countersHtml = () => "", viewHeadHtml = () => "", segBtn = () => "", sortOpts = () => "";
const groupOpts = () => "", pendingBar = () => "", selectionBar = () => "";
const selectionBarVisible = () => false;
const catalogHtml = () => "", skeletonRows = () => "";
const wireFrame = () => {}, renderRows = () => {};
const onProviders = () => [];
let S = { cat: { open: false }, config: null, lineups: [], lineup: "", q: "", mode: "list",
  narrow: { matches: false }, tab: "others", view: {}, pending: new Map(), loading: true,
  channels: [], providers: [], selected: new Set(), sort: "manual", filter: "all", group: "" };
""" + grab("othersTab") + grab("const gridOn") + grab("frameSignature") + grab("renderFrameInner")
        others_html, dvr_html = self.run_js(setup, """
renderFrameInner();
const othersHtml = root.innerHTML;
S.tab = "dvr";
renderFrameInner();
return [othersHtml, root.innerHTML];""")
        self.assertNotIn("data-check-all", others_html)
        self.assertNotIn("phone-select-all", others_html)
        self.assertIn("data-check-all", dvr_html)
        self.assertIn("phone-select-all", dvr_html)

    def test_catalog_panel_focuses_search_and_traps_tab(self):
        setup = """
const calls = [];
let S = { cat: { open: true } };
const root = {};
const renderFrame = () => calls.push("frame");
const loadCatalog = () => calls.push("load");
const catQ = { focused: false, focus() { this.focused = true; } };
const toggleBtn = { focused: false, focus() { this.focused = true; } };
const panel = { contains: () => true };
const $ = (sel) => (sel === "#catQ" ? catQ : sel.includes("toggle-catalog") ? toggleBtn : panel);
const foc = (tabIndex = 0) => ({ disabled: false, offsetParent: {}, tabIndex, focused: false, focus() { this.focused = true; } });
const f1 = foc(), f2 = foc(), f3 = foc(), fNeg = foc(-1);
const $$ = () => [f1, f2, f3, fNeg];
document.activeElement = f3;
const sidebar = {inert: false}, mobile = {inert: false};
document.querySelector = (sel) => sel === ".sidebar" ? sidebar : sel === "#mobileBar" ? mobile : null;
""" + grab("shellInert") + grab("setCatalog") + grab("onCatalogKey")
        got = self.run_js(setup, """
const out = [];
setCatalog(true); out.push(catQ.focused, calls.join(","), sidebar.inert, mobile.inert); calls.length = 0; catQ.focused = false;
setCatalog(false); out.push(toggleBtn.focused, S.cat.open); toggleBtn.focused = false;
S.cat.open = true;
let prevented = false;
onCatalogKey({ key: "Tab", shiftKey: false, target: panel, preventDefault: () => { prevented = true; } });
out.push(prevented, f1.focused);                       // Tab on last wraps to first
document.activeElement = f2; prevented = false;
onCatalogKey({ key: "Tab", shiftKey: false, target: panel, preventDefault: () => { prevented = true; } });
out.push(prevented);                                   // Tab in the middle is free
document.activeElement = fNeg; prevented = false;
onCatalogKey({ key: "Tab", shiftKey: false, target: panel, preventDefault: () => { prevented = true; } });
out.push(prevented);                                   // a tabindex=-1 control is no trap stop
onCatalogKey({ key: "Escape", target: panel, preventDefault() {}, stopPropagation() {} });
out.push(S.cat.open, toggleBtn.focused, sidebar.inert, mobile.inert);   // Escape closes, shell live again
return out;""")
        self.assertEqual(got, [True, "frame,load", True, True, True, False, True, True, False, False, False, True, False, False])

    def test_order_list_empty_text_is_the_callers(self):
        setup = """
const bList = { html: "", set innerHTML(v) { this.html = v; }, get innerHTML() { return this.html; }, addEventListener() {} };
const $ = () => bList;
const icon = () => ""; const esc = String; const providerName = () => "Prov"; const fcPill = () => "";
const refKey = (s) => s.provider + ":" + s.stream_id;
const confirmDialog = async () => true;
let S = { providers: [] };
const el = { addEventListener() {} };
""" + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const a = (orderList(el, [], {}), bList.innerHTML);
const b = (orderList(el, [], { emptyText: "No streams. Add one from the right." }), bList.innerHTML);
return [a.includes("No streams yet."), b.includes("No streams. Add one from the right.")];""")
        self.assertEqual(got, [True, True])

    def test_order_list_names_and_refocuses_after_a_change(self):
        setup = """
const focused = [];
const handlers = {};
const bList = { html: "", set innerHTML(v) { this.html = v; }, get innerHTML() { return this.html; }, addEventListener() {} };
const $ = (sel) => (sel === "#bList" ? bList : { focus() { focused.push(sel); } });
const $$ = () => [];
const icon = () => ""; const esc = String; const providerName = () => "Beta IPTV"; const fcPill = () => "";
const refKey = (s) => s.provider + ":" + s.stream_id;
const confirmDialog = async () => true;
let S = { providers: [] };
const el = { addEventListener(n, f) { handlers[n] = f; } };
""" + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const streams = [
  { provider: "p2", stream_id: "1", name: "A" },
  { provider: "p2", stream_id: "2", name: "B" },
  { provider: "p2", stream_id: "3", name: "C" },
];
orderList(el, streams, { first: true });
const html = bList.innerHTML;
handlers.change({ target: { closest: (s) => (s === "[data-boff]" ? { dataset: { boff: "1" }, checked: true } : null) } });
handlers.click({ target: { closest: (s) => (s === "[data-bfirst]" ? { dataset: { bfirst: "2" } } : null) } });
handlers.click({ target: { closest: (s) => (s === "[data-rm]" ? { dataset: { rm: "1" } } : null) } });
return [html.includes('aria-label="Remove B (Beta IPTV)"'), html.includes('aria-label="Disable B (Beta IPTV)"'), focused];""")
        self.assertEqual(got, [True, True, [
            '.backup-item[data-i="1"] [data-boff]',
            '.backup-item[data-i="0"] [data-bdrag]',
            '.backup-item[data-i="1"] [data-rm]',
        ]])

    # The fake DOM the drag tests need: #bList captures the pointer handlers and reports three 20px rows.
    ORDERLIST_DOM = """
const ops = [];
const elHandlers = {}, listHandlers = {};
const itemStub = (k) => ({ getBoundingClientRect: () => ({ top: k * 20, height: 20 }),
  classList: { add() {}, remove() {} } });
const bList = { html: "", set innerHTML(v) { this.html = v; }, get innerHTML() { return this.html; },
  addEventListener(n, f) { listHandlers[n] = f; },
  getBoundingClientRect: () => ({ top: 0, left: 0, right: 100, bottom: 60 }),
  querySelector: () => itemStub(0), querySelectorAll: () => [0, 1, 2].map(itemStub),
  setPointerCapture() {}, releasePointerCapture() {}, classList: { add() {}, remove() {} } };
const $ = (sel) => (sel === "#bList" ? bList : { focus() {} });
const $$ = () => [];
const icon = () => ""; const esc = String; const providerName = () => "Prov"; const fcPill = () => "";
const refKey = (s) => s.provider + ":" + s.stream_id;
const confirmDialog = async () => true;
let S = { providers: [] };
const el = { addEventListener(n, f) { elHandlers[n] = f; } };
const altArrow = (i, key) => ({ target: { closest: (s) => (s === "[data-bdrag]"
  ? { closest: () => ({ dataset: { i: String(i) } }) } : null) }, altKey: true, key, preventDefault() {} });
"""

    def test_order_list_move_ops_name_the_anchor_copy(self):
        # REV9/REV3/CR8: with the moved stream already removed, the neighbor's occurrence excludes the
        # moved copy, and both copies carry the disabled flag they held when the edit was made.
        setup = self.ORDERLIST_DOM + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const onOp = (op) => ops.push(op);
// Alt+Down on the first of two copies of p1/11, the second disabled: the moved copy itself must not
// count toward the anchor's occurrence (the buggy op named beforeOcc 1, the disabled copy).
const a = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p2", stream_id: "21", name: "B" },
  { provider: "p1", stream_id: "11", name: "A dup", disabled: true },
];
orderList(el, a, { onOp });
elHandlers.keydown(altArrow(0, "ArrowDown"));
// Alt+Up on the disabled copy, onto the enabled one.
const b = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p1", stream_id: "11", name: "A dup", disabled: true },
  { provider: "p2", stream_id: "21", name: "B" },
];
orderList(el, b, { onOp });
elHandlers.keydown(altArrow(1, "ArrowUp"));
// Drag the first row past the second row's middle only (rows are 20px: middles at 10, 30, 50).
const c = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p2", stream_id: "21", name: "B" },
  { provider: "p1", stream_id: "11", name: "A dup", disabled: true },
];
orderList(el, c, { onOp });
listHandlers.pointerdown({ target: { closest: (s) => (s === ".backup-item" ? { dataset: { i: "0" } } : null) },
  button: 0, clientY: 10, pointerId: 1 });
listHandlers.pointermove({ pointerId: 1, clientY: 35, preventDefault() {} });
listHandlers.pointerup({ pointerId: 1 });
return [ops, a.map((s) => s.name), b.map((s) => s.name), c.map((s) => s.name)];""")
        down = {"type": "move", "key": "p1:11", "occ": 0, "wasDisabled": False, "baseCount": 2,
                "baseSig": "p1:11,p2:21,p1:11!",
                "beforeKey": "p1:11", "beforeOcc": 0, "beforeDisabled": True, "beforeCount": 1}
        up = {"type": "move", "key": "p1:11", "occ": 1, "wasDisabled": True, "baseCount": 2,
              "baseSig": "p1:11,p1:11!,p2:21",
              "beforeKey": "p1:11", "beforeOcc": 0, "beforeDisabled": False, "beforeCount": 1}
        self.assertEqual(got, [[down, up, down],
                               ["B", "A", "A dup"], ["A dup", "A", "B"], ["B", "A", "A dup"]])

    def test_order_list_primary_row_is_the_first_playable_stream(self):
        # REV6: the primary class and the Primary badge name the first stream that can play,
        # not simply the first row.
        setup = self.ORDERLIST_DOM + grab("const streamTag") + grab("orderList")
        html = self.run_js(setup, """
const streams = [
  { provider: "p1", stream_id: "11", name: "Off", disabled: true },
  { provider: "p1", stream_id: "12", name: "Gone", missing: true },
  { provider: "p1", stream_id: "13", name: "Playable" },
];
orderList(el, streams, { onOp: () => {} });
return bList.innerHTML;""")
        rows = html.split('<div class="backup-item')[1:]
        self.assertEqual(len(rows), 3)
        for i, row in enumerate(rows):
            self.assertIn('data-i="%d"' % i, row)
        classes = [re.match(r'([^"]*)"', r).group(1) for r in rows]
        self.assertEqual(["primary" in c.split() for c in classes], [False, False, True])
        self.assertEqual(["Primary" in r for r in rows], [False, False, True])

    def test_order_list_second_pointer_cannot_take_over_a_drag(self):
        # Round 28: a second finger's pointerdown mid-drag is ignored (it would snapshot the
        # already-reordered draft); the first pointer's cancel restores the pre-drag order.
        setup = self.ORDERLIST_DOM + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const onOp = (op) => ops.push(op);
const streams = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p2", stream_id: "21", name: "B" },
  { provider: "p1", stream_id: "31", name: "C" },
];
orderList(el, streams, { onOp });
listHandlers.pointerdown({ target: { closest: (s) => (s === ".backup-item" ? { dataset: { i: "0" } } : null) },
  button: 0, clientY: 10, pointerId: 1 });
listHandlers.pointermove({ pointerId: 1, clientY: 35, preventDefault() {} });
listHandlers.pointerdown({ target: { closest: (s) => (s === ".backup-item" ? { dataset: { i: "2" } } : null) },
  button: 0, clientY: 50, pointerId: 2 });
listHandlers.pointercancel({ pointerId: 1 });
listHandlers.pointerup({ pointerId: 1 });
return [ops, streams.map((s) => s.name)];""")
        self.assertEqual(got, [[], ["A", "B", "C"]])

    def test_sort_falls_back_to_coax_order_until_the_first_check(self):
        # Rounds 38-39: an unchecked first read (DVR unreachable) leaves Coax order in effect
        # (menu and rows alike) and hides the DVR-number option; the chosen mode resumes after
        # a successful check.
        setup = """
let S = { sort: "dvr", view: { checked: false }, channels: [{ id: 1 }, { id: 2 }] };
""" + grab("effectiveSort") + grab("sortOpts") + grab("sortEntries")
        got = self.run_js(setup, """
const entries = [{ channel: { id: 1 }, row: { number: "20" } }, { channel: { id: 2 }, row: { number: "10" } }];
const before = [effectiveSort(), sortOpts().includes("DVR number"),
                sortEntries(entries).map((e) => e.channel.id).join(",")];
S.view = { checked: true };
return [...before, effectiveSort(), sortOpts().includes("DVR number"),
        sortEntries(entries).map((e) => e.channel.id).join(",")];""")
        self.assertEqual(got, ["manual", False, "1,2", "dvr", True, "2,1"])

    def test_render_frame_is_deferred_while_a_row_drag_is_active(self):
        # Round 38: a frame rebuild during a row drag would strand the drag on a fresh table
        # body; it is owed instead and applied when the drag ends (rowDrag cleared by dragend).
        setup = """
const calls = [];
const root = {};
globalThis.window = { scrollY: 0, scrollTo() {} };
let rowDrag = true;
const $ = () => null;
const normalizeFilters = () => {}, saveDraft = () => {}, captureFrameFocus = () => null,
      restoreFrameFocus = () => {};
const renderFrameInner = () => calls.push(["inner"]);
let S = {};
""" + grab("renderFrame")
        got = self.run_js(setup, """
renderFrame();
const owed = S._frameOwed === true && calls.length === 0;
rowDrag = false;
if (S._frameOwed) { S._frameOwed = false; renderFrame(); }
return [owed, calls];""")
        self.assertEqual(got, [True, [["inner"]]])

    def test_order_list_redraw_keeps_focus_on_the_same_control(self):
        # Round 39: a refusal/recovery redraw after the optimistic one must not drop keyboard
        # focus to <body>: the same row's same control is refocused.
        setup = """
const focused = [];
const handlers = {};
const bList = { html: "", set innerHTML(v) { this.html = v; }, get innerHTML() { return this.html; },
  addEventListener() {}, getBoundingClientRect: () => ({ top: 0, left: 0, right: 100, bottom: 60 }),
  contains: (el) => el === document.activeElement };
const $ = (sel) => (sel === "#bList" ? bList : { focus() { focused.push(sel); } });
const $$ = () => [];
const icon = () => ""; const esc = String; const providerName = () => "Beta IPTV"; const fcPill = () => "";
const refKey = (s) => s.provider + ":" + s.stream_id;
const confirmDialog = async () => true;
let S = { providers: [] };
const el = { addEventListener(n, f) { handlers[n] = f; }, contains: (x) => x === document.activeElement };
""" + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const streams = [
  { provider: "p2", stream_id: "1", name: "A" },
  { provider: "p2", stream_id: "2", name: "B" },
];
orderList(el, streams, { keepOne: true, onOp: () => {} });
focused.length = 0;
document.activeElement = { dataset: { boff: "1" }, hasAttribute: (a) => a === "data-boff",
  closest: (s) => (s === ".backup-item" ? { dataset: { i: "1" } } : null) };
handlers.change({ target: { closest: (s) => (s === "[data-boff]" ? { dataset: { boff: "1" }, checked: true } : null) } });
return focused;""")
        self.assertEqual(got[-1], '.backup-item[data-i="1"] [data-boff]')

    def test_order_list_release_outside_the_list_cancels_the_move(self):
        # Round 37: pointer capture delivers the release outside the list too: that cancels
        # (pre-drag order restored, no op) instead of committing beside the last row.
        setup = self.ORDERLIST_DOM + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const onOp = (op) => ops.push(op);
const streams = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p2", stream_id: "21", name: "B" },
  { provider: "p1", stream_id: "31", name: "C" },
];
orderList(el, streams, { onOp });
listHandlers.pointerdown({ target: { closest: (s) => (s === ".backup-item" ? { dataset: { i: "0" } } : null) },
  button: 0, clientY: 10, pointerId: 1 });
listHandlers.pointermove({ pointerId: 1, clientY: 35, preventDefault() {} });
listHandlers.pointerup({ pointerId: 1, clientX: 500, clientY: 35 });
return [ops, streams.map((s) => s.name)];""")
        self.assertEqual(got, [[], ["A", "B", "C"]])

    def test_order_list_remove_focus_falls_back_to_the_drag_handle_on_the_last_stream(self):
        # Round 28: removing the second-to-last stream hides Remove (keepOne): focus lands on
        # the remaining row's drag handle instead of falling to <body>.
        setup = """
const focused = [];
const handlers = {};
const bList = { html: "", set innerHTML(v) { this.html = v; }, get innerHTML() { return this.html; }, addEventListener() {} };
const $ = (sel) => (sel === "#bList" ? bList : sel.includes("data-bdrag") ? { focus() { focused.push(sel); } } : null);
const $$ = () => [];
const icon = () => ""; const esc = String; const providerName = () => "Beta IPTV"; const fcPill = () => "";
const refKey = (s) => s.provider + ":" + s.stream_id;
const confirmDialog = async () => true;
let S = { providers: [] };
const el = { addEventListener(n, f) { handlers[n] = f; } };
""" + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const ops = [];
const streams = [
  { provider: "p2", stream_id: "1", name: "A" },
  { provider: "p2", stream_id: "2", name: "B" },
];
orderList(el, streams, { keepOne: true, onOp: (op) => ops.push(op) });
handlers.click({ target: { closest: (s) => (s === "[data-rm]" ? { dataset: { rm: "1" } } : null) } });
return [focused, ops.map((o) => o.type), streams.map((s) => s.name)];""")
        self.assertEqual(got, [['.backup-item[data-i="0"] [data-bdrag]'], ["remove"], ["A"]])

    def test_order_list_drag_is_cancelled_when_the_draft_is_rebuilt_under_it(self):
        # A rebuild from the server replaces the draft with fresh copies mid-drag: the drag holds the old
        # object for row C, so draw and the stray pointermove cancel it instead of splicing at a stale
        # index, and its pointerup emits no move op.
        setup = self.ORDERLIST_DOM + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const onOp = (op) => ops.push(op);
const streams = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p1", stream_id: "12", name: "B" },
  { provider: "p1", stream_id: "13", name: "C" },
];
const draw = orderList(el, streams, { onOp });
let threw = false;
try {
  listHandlers.pointerdown({ target: { closest: (s) => (s === ".backup-item" ? { dataset: { i: "2" } } : null) },
    button: 0, clientY: 42, pointerId: 1 });
  listHandlers.pointermove({ pointerId: 1, clientY: 47, preventDefault() {} });
  streams.splice(0, streams.length, { provider: "p1", stream_id: "11", name: "A" }, { provider: "p1", stream_id: "12", name: "B" });
  draw();
  listHandlers.pointermove({ pointerId: 1, clientY: 30, preventDefault() {} });
  listHandlers.pointerup({ pointerId: 1 });
} catch (e) { threw = true; }
return [threw, ops.length, streams.map((s) => s.provider + ":" + s.stream_id)];""")
        self.assertEqual(got, [False, 0, ["p1:11", "p1:12"]])

    def test_order_list_drag_rebinds_to_the_rebuilt_copy_of_the_same_stream(self):
        # Round 10: a rebuild replaces the draft with fresh copies mid-drag; when the dragged copy
        # (same key, occurrence and disabled flag) is still there, draw/pointermove rebind to the
        # copy instead of cancelling, and the drop emits C's move op. When the copy's disabled
        # flag flipped, it is a different copy for this purpose: cancelled, no op.
        setup = self.ORDERLIST_DOM + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const onOp = (op) => ops.push(op);
const streams = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p1", stream_id: "12", name: "B" },
  { provider: "p1", stream_id: "13", name: "C" },
];
const draw = orderList(el, streams, { onOp });
let threw = false;
try {
  listHandlers.pointerdown({ target: { closest: (s) => (s === ".backup-item" ? { dataset: { i: "2" } } : null) },
    button: 0, clientY: 42, pointerId: 1 });
  listHandlers.pointermove({ pointerId: 1, clientY: 47, preventDefault() {} });
  const fresh = streams.map((s) => ({ ...s }));
  streams.splice(0, streams.length, ...fresh);
  draw();
  listHandlers.pointermove({ pointerId: 1, clientY: 15, preventDefault() {} });
  listHandlers.pointerup({ pointerId: 1 });
} catch (e) { threw = true; }
return [threw, ops, streams.map((s) => s.name)];""")
        self.assertEqual(got, [False, [{"type": "move", "key": "p1:13", "occ": 0, "wasDisabled": False,
                                        "baseCount": 1, "baseSig": "p1:11,p1:12,p1:13",
                                        "beforeKey": "p1:12", "beforeOcc": 0, "beforeDisabled": False,
                                        "beforeCount": 1}],
                               ["A", "C", "B"]])
        flipped = self.run_js(setup, """
const onOp = (op) => ops.push(op);
const streams = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p1", stream_id: "12", name: "B" },
  { provider: "p1", stream_id: "13", name: "C" },
];
const draw = orderList(el, streams, { onOp });
let threw = false;
try {
  listHandlers.pointerdown({ target: { closest: (s) => (s === ".backup-item" ? { dataset: { i: "2" } } : null) },
    button: 0, clientY: 42, pointerId: 1 });
  listHandlers.pointermove({ pointerId: 1, clientY: 47, preventDefault() {} });
  streams.splice(0, streams.length,
    { provider: "p1", stream_id: "11", name: "A" }, { provider: "p1", stream_id: "12", name: "B" },
    { provider: "p1", stream_id: "13", name: "C", disabled: true });
  draw();
  listHandlers.pointermove({ pointerId: 1, clientY: 15, preventDefault() {} });
  listHandlers.pointerup({ pointerId: 1 });
} catch (e) { threw = true; }
return [threw, ops, streams.map((s) => s.provider + ":" + s.stream_id)];""")
        self.assertEqual(flipped, [False, [], ["p1:11", "p1:12", "p1:13"]])

    def test_order_list_drag_cancels_when_a_rebuild_moves_a_duplicate_copy(self):
        # Round 14: dragging the second copy of a duplicated ref when a rebuild (another editor's
        # reorder, as fresh objects) changes the list signature: key+occurrence+flag can name the
        # other copy now, so the gesture cancels and emits no move, unlike a unique ref's rebind.
        setup = self.ORDERLIST_DOM + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const onOp = (op) => ops.push(op);
const streams = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p1", stream_id: "12", name: "B" },
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p1", stream_id: "13", name: "C" },
];
const draw = orderList(el, streams, { onOp });
let threw = false;
try {
  listHandlers.pointerdown({ target: { closest: (s) => (s === ".backup-item" ? { dataset: { i: "2" } } : null) },
    button: 0, clientY: 42, pointerId: 1 });
  listHandlers.pointermove({ pointerId: 1, clientY: 47, preventDefault() {} });
  const fresh = [streams[1], streams[2], streams[3], streams[0]].map((s) => ({ ...s }));
  streams.splice(0, streams.length, ...fresh);
  draw();
  listHandlers.pointermove({ pointerId: 1, clientY: 15, preventDefault() {} });
  listHandlers.pointerup({ pointerId: 1 });
} catch (e) { threw = true; }
return [threw, ops, streams.map((s) => s.name)];""")
        self.assertEqual(got, [False, [], ["B", "A", "C", "A"]])

    def test_order_list_pointercancel_restores_the_pre_drag_order_and_emits_no_op(self):
        # An interrupted gesture (pointercancel) saves nothing: the draft goes back to the order it had
        # at pointerdown, no move op is emitted, and a pointerup after the cancel emits nothing either.
        setup = self.ORDERLIST_DOM + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const onOp = (op) => ops.push(op);
const streams = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p2", stream_id: "21", name: "B" },
  { provider: "p1", stream_id: "12", name: "C" },
];
orderList(el, streams, { onOp });
let threw = false;
try {
  listHandlers.pointerdown({ target: { closest: (s) => (s === ".backup-item" ? { dataset: { i: "0" } } : null) },
    button: 0, clientY: 10, pointerId: 1 });
  listHandlers.pointermove({ pointerId: 1, clientY: 35, preventDefault() {} });
  var mid = streams.map((s) => s.provider + ":" + s.stream_id);
  listHandlers.pointercancel({ pointerId: 1 });
  listHandlers.pointerup({ pointerId: 1 });
} catch (e) { threw = true; }
return [threw, mid, streams.map((s) => s.provider + ":" + s.stream_id), ops];""")
        self.assertEqual(got, [False, ["p2:21", "p1:11", "p1:12"], ["p1:11", "p2:21", "p1:12"], []])

    def test_order_list_alt_move_carries_the_copies_baseline_counts(self):
        # Round 8: a move on [A, B, A] occ 0 carries baseCount 2 (both copies of the moved key at
        # capture) and beforeCount 1 (copies of the anchor key excluding the moved copy).
        setup = self.ORDERLIST_DOM + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const onOp = (op) => ops.push(op);
const streams = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p2", stream_id: "21", name: "B" },
  { provider: "p1", stream_id: "11", name: "A2" },
];
orderList(el, streams, { onOp });
elHandlers.keydown(altArrow(0, "ArrowDown"));
return [ops, streams.map((s) => s.name)];""")
        self.assertEqual(got, [[{"type": "move", "key": "p1:11", "occ": 0, "wasDisabled": False, "baseCount": 2,
                                 "baseSig": "p1:11,p2:21,p1:11",
                                 "beforeKey": "p1:11", "beforeOcc": 0, "beforeDisabled": False, "beforeCount": 1}],
                               ["B", "A", "A2"]])

    def test_order_list_alt_move_of_the_second_copy_focuses_the_moved_row_not_the_first_copy(self):
        # Round 10 fold-in: focusRef is by row index (focusRef(j, ctl) in the Alt handler). Moving
        # the SECOND copy of p1:11 up lands it at data-i="1"; the old key-based focus found the
        # first copy and focused data-i="0". The $ stub records the selector handed to focus().
        setup = ("const focused = [];\n" + self.ORDERLIST_DOM.replace(
            'const $ = (sel) => (sel === "#bList" ? bList : { focus() {} });',
            'const $ = (sel) => (sel === "#bList" ? bList : { focus: () => focused.push(sel) });')
            + grab("const streamTag") + grab("orderList"))
        got = self.run_js(setup, """
const onOp = (op) => ops.push(op);
const streams = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p2", stream_id: "21", name: "B" },
  { provider: "p1", stream_id: "11", name: "A dup" },
];
orderList(el, streams, { onOp });
elHandlers.keydown(altArrow(2, "ArrowUp"));
return [focused, ops, streams.map((s) => s.name)];""")
        self.assertEqual(got, [['.backup-item[data-i="1"] [data-bdrag]'],
                               [{"type": "move", "key": "p1:11", "occ": 1, "wasDisabled": False, "baseCount": 2,
                                 "baseSig": "p1:11,p2:21,p1:11",
                                 "beforeKey": "p2:21", "beforeOcc": 0, "beforeDisabled": False, "beforeCount": 1}],
                               ["A", "A dup", "B"]])

    def test_order_list_play_first_emits_a_first_op_with_the_draft_signature(self):
        # Round 9: Play first is its own op type (no anchor beside the old head), carrying baseSig,
        # the draft's signature at the click; the draft itself moves the stream to the head.
        setup = self.ORDERLIST_DOM + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const onOp = (op) => ops.push(op);
const streams = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p2", stream_id: "21", name: "B" },
  { provider: "p1", stream_id: "31", name: "C" },
];
orderList(el, streams, { first: true, onOp });
elHandlers.click({ target: { closest: (s) => (s === "[data-bfirst]" ? { dataset: { bfirst: "2" } } : null) } });
return [ops, streams.map((s) => s.name)];""")
        self.assertEqual(got, [[{"type": "first", "key": "p1:31", "occ": 0, "wasDisabled": False, "baseCount": 1,
                                 "baseSig": "p1:11,p2:21,p1:31"}],
                               ["C", "A", "B"]])
        self.assertNotIn("beforeKey", got[0][0])   # a "first" op names no anchor

    def test_order_list_remove_and_disable_ops_carry_the_draft_signature(self):
        # Round 9: every op carries baseSig (the draft as captured, before the edit lands).
        setup = self.ORDERLIST_DOM + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const onOp = (op) => ops.push(op);
const click = (sel, dataset) => elHandlers.click({ target: { closest: (s) => (s === sel ? { dataset } : null) } });
const a = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p2", stream_id: "21", name: "B" },
];
orderList(el, a, { onOp });
elHandlers.change({ target: { closest: (s) => (s === "[data-boff]" ? { dataset: { boff: "1" }, checked: true } : null) } });
click("[data-rm]", { rm: "0" });
return ops;""")
        self.assertEqual(got, [
            {"type": "disable", "key": "p2:21", "occ": 0, "wasDisabled": False, "baseCount": 1,
             "baseSig": "p1:11,p2:21", "disabled": True},
            {"type": "remove", "key": "p1:11", "occ": 0, "wasDisabled": False, "baseCount": 1,
             "baseSig": "p1:11,p2:21!"}])

    def test_order_list_keep_one_hides_remove_on_the_last_stream(self):
        # Round 9 (the streams dialog passes keepOne): with one stream there is no remove button;
        # with two there is, and without keepOne the last stream keeps its button too.
        setup = self.ORDERLIST_DOM + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const one = [{ provider: "p1", stream_id: "11", name: "A" }];
const two = [{ provider: "p1", stream_id: "11", name: "A" }, { provider: "p2", stream_id: "21", name: "B" }];
orderList(el, one, { keepOne: true, onOp: () => {} });
const oneHtml = bList.innerHTML;
orderList(el, two, { keepOne: true, onOp: () => {} });
const twoHtml = bList.innerHTML;
orderList(el, one, { onOp: () => {} });
return [oneHtml.includes("data-rm"), twoHtml.includes("data-rm"), bList.innerHTML.includes("data-rm")];""")
        self.assertEqual(got, [False, True, True])
        self.assertIn("keepOne: true", grab("streamsModal"))   # the dialog itself passes it

    def test_frame_focus_signature_names_each_control(self):
        setup = """
const el = (attrs = {}, o = {}) => ({ id: o.id || "", tagName: o.tagName || "BUTTON",
  value: o.value || "", defaultValue: o.defaultValue || "", selectionStart: o.start ?? null, selectionEnd: o.end ?? null,
  hasAttribute: (n) => n in attrs, getAttribute: (n) => attrs[n] ?? null,
  closest: (s) => (o.closest || {})[s] || null });
const inToolbar = { ".toolbar": {} }, inCounters = { ".counters": {} }, inPanel = { ".cat-panel": {} }, inHead = { ".page-head": {} };
const row5 = { "tr[data-id]": { dataset: { id: "5" } } };
""" + grab("frameFocusSig") + grab("sigFor")
        got = self.run_js(setup, """
return [
  frameFocusSig(el({ "data-tab": "events" })).sel,
  frameFocusSig(el({ "data-filter": "review" }, { closest: inToolbar })).sel,
  frameFocusSig(el({ "data-filter": "review" }, { closest: inCounters })).sel,
  frameFocusSig(el({}, { id: "sortSel", tagName: "SELECT" })).sel,
  frameFocusSig(el({ "data-sel": "" }, { tagName: "INPUT", closest: row5 })).sel,
  frameFocusSig(el({ "data-act": "panel" }, { closest: row5 })).sel,
  frameFocusSig(el({ "data-act": "toggle-catalog" }, { closest: inPanel })).sel,
  frameFocusSig(el({ "data-act": "toggle-catalog" }, { closest: inHead })).sel,
  frameFocusSig(el({ "data-ch-q": "" }, { tagName: "INPUT", value: "cat", defaultValue: "", start: 3, end: 3, closest: inToolbar })),
  frameFocusSig(el({ "data-act": "dvr-sync", "data-lineup": "main" })).sel,
  frameFocusSig(el({ "data-act": "dvr-sync", "data-lineup": "kids" })).sel,
  frameFocusSig(el({ "data-check-all": "" }, { closest: { ".phone-select-all": {} } })).sel,
  frameFocusSig(el({ "data-check-all": "" }, { closest: { ".table-wrap": {} } })).sel,
];""")
        self.assertEqual(got[:8], ['[data-tab="events"]', '.toolbar [data-filter="review"]', '.counters [data-filter="review"]',
                                   '#sortSel', 'tr[data-id="5"] [data-sel=""]', 'tr[data-id="5"] [data-act="panel"]',
                                   '.cat-panel [data-act="toggle-catalog"]', '.page-head [data-act="toggle-catalog"]'])
        self.assertEqual(got[8], {"sel": '.toolbar [data-ch-q=""]', "value": "cat", "typed": True, "start": 3, "end": 3})
        # One Sync per differing lineup: the signature names the lineup, or the restore lands on the first Sync.
        self.assertEqual(got[9:11], ['[data-act="dvr-sync"][data-lineup="main"]', '[data-act="dvr-sync"][data-lineup="kids"]'])
        # The two Select all boxes share one attribute: each is named by its own region (CR5).
        self.assertEqual(got[11:], ['.phone-select-all [data-check-all=""]', '.table-wrap [data-check-all=""]'])

    def test_frame_focus_signature_names_the_catalog_retry_button(self):
        # Round 10: the catalog error state's Retry button carries data-act="cat-retry", the stable
        # signature frameFocusSig names inside .cat-panel (the inline onclick is unchanged).
        setup = """
const el = (attrs = {}, o = {}) => ({ id: o.id || "", tagName: o.tagName || "BUTTON",
  value: o.value || "", defaultValue: o.defaultValue || "", selectionStart: o.start ?? null, selectionEnd: o.end ?? null,
  hasAttribute: (n) => n in attrs, getAttribute: (n) => attrs[n] ?? null,
  closest: (s) => (o.closest || {})[s] || null });
""" + grab("frameFocusSig") + grab("sigFor")
        got = self.run_js(setup, """
return frameFocusSig({ hasAttribute: (n) => n === "data-act", getAttribute: () => "cat-retry",
  closest: (s) => (s === ".cat-panel" ? {} : null), tagName: "BUTTON" }).sel;""")
        self.assertEqual(got, '.cat-panel [data-act="cat-retry"]')

    def test_frame_focus_signature_names_grid_controls(self):
        setup = """
const el = (attrs = {}, o = {}) => ({ id: o.id || "", tagName: o.tagName || "BUTTON",
  value: o.value || "", defaultValue: o.defaultValue || "", selectionStart: o.start ?? null, selectionEnd: o.end ?? null,
  hasAttribute: (n) => n in attrs, getAttribute: (n) => attrs[n] ?? null,
  closest: (s) => (o.closest || {})[s] || null });
const inToolbar = { ".toolbar": {} };
const row5 = { "tr[data-id]": { dataset: { id: "5" } } };
""" + grab("frameFocusSig") + grab("sigFor")
        got = self.run_js(setup, """
return [
  frameFocusSig(el({ "data-mode": "list" }, { closest: inToolbar })).sel,
  frameFocusSig(el({ "data-mode": "grid" }, { closest: inToolbar })).sel,
  frameFocusSig(el({ "data-grid-first": "", "data-provider": "p2", "data-stream": "22" }, { closest: row5 })).sel,
  frameFocusSig(el({ "data-grid-add": "", "data-provider": "p2", "data-stream": "22" }, { closest: row5 })).sel,
  frameFocusSig(el({ "data-act": "grid-head", "data-provider": "p2" })).sel,
  frameFocusSig(el({}, { id: "useFirstSel", tagName: "SELECT" })).sel,
];""")
        # A bare data-grid-* attribute collides across provider columns, so the signature names provider and stream.
        self.assertEqual(got, ['.toolbar [data-mode="list"]', '.toolbar [data-mode="grid"]',
                               'tr[data-id="5"] [data-grid-first=""][data-provider="p2"][data-stream="22"]',
                               'tr[data-id="5"] [data-grid-add=""][data-provider="p2"][data-stream="22"]',
                               '[data-act="grid-head"][data-provider="p2"]', '#useFirstSel'])

    def test_frame_focus_restore_refocuses_the_captured_control(self):
        setup = """
const el = (attrs = {}, o = {}) => ({ id: o.id || "", tagName: o.tagName || "BUTTON",
  value: o.value || "", defaultValue: o.defaultValue || "", selectionStart: o.start ?? null, selectionEnd: o.end ?? null,
  hasAttribute: (n) => n in attrs, getAttribute: (n) => attrs[n] ?? null,
  closest: (s) => (o.closest || {})[s] || null });
const active = el({ "data-ch-q": "" }, { tagName: "INPUT", value: "cat", defaultValue: "", start: 3, end: 3, closest: { ".toolbar": {} } });
const target = { value: "", focused: false, sel: null, focus() { this.focused = true; }, setSelectionRange(a, b) { this.sel = [a, b]; } };
const seen = [];
const root = { contains: (x) => x === active, querySelector: (s) => { seen.push(s); return target; } };
document.activeElement = active;
""" + grab("frameFocusSig") + grab("sigFor") + grab("captureFrameFocus") + grab("restoreFrameFocus")
        got = self.run_js(setup, """
const sig = captureFrameFocus();
restoreFrameFocus(sig);
const first = [sig.sel, target.focused, target.value, target.sel, seen];
target.focused = false;
restoreFrameFocus(null);
return [...first, target.focused];""")
        self.assertEqual(got, ['.toolbar [data-ch-q=""]', True, "cat", [3, 3], ['.toolbar [data-ch-q=""]'], False])
        self.assertNotIn("cs.outerHTML !== html", read("pages", "channels.js"))

    def test_post_save_focus_sig_turns_a_plus_cell_into_its_filled_cell(self):
        add = {"sel": 'tr[data-id="5"] [data-grid-add=""][data-provider="p2"][data-stream="22"]',
               "value": "", "typed": False, "start": None, "end": None}
        first = {"sel": 'tr[data-id="5"] [data-grid-first=""][data-provider="p2"][data-stream="22"]',
                 "value": "", "typed": False, "start": None, "end": None}
        got = self.run_js(grab("postSaveFocusSig"), """
return [postSaveFocusSig(%s), postSaveFocusSig(%s), postSaveFocusSig(null)];"""
                         % (json.dumps(add), json.dumps(first)))
        # A "+" becomes the filled cell it was just saved as, keeping its provider and stream extras;
        # a filled cell's signature is already the post-save one, and there is no signature to derive from none.
        self.assertEqual(got, [first, first, None])

    def save_first_run(self, ch, provider, matches, sig_sel, fail=False, fresh=None, shown="", is_add=False,
                       getfail=False, stale=False):
        """saveFirst on one channel/provider against stubbed api, toast, reload and focus restore (real planUseFirst).
        `fresh` is what api.getChannel returns (the channel as stored now); `shown`/`is_add` name the clicked cell.
        `getfail` makes the re-read throw "reread boom"; `stale` makes the server answer stale for this channel.
        The restore stub reports found (true), as restoreFrameFocus now does when the cell is there."""
        orders_tail = ('throw new Error("boom");' if fail
                       else 'return { updated: [], stale: [%d] };' % ch["id"] if stale else 'return {};')
        setup = """
const calls = [];
const fresh = %s;
const api = { getChannel: async (id) => { calls.push(["getChannel", id]); %s return JSON.parse(JSON.stringify(fresh)); },
              streamOrders: async (items) => { calls.push(["streamOrders", items]); %s } };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (what, err) => calls.push(["toastError", what, err && err.message]);
const providerName = (provs, id) => ({ p1: "Alpha TV", p2: "Beta IPTV" })[id] || id;
const reload = async () => { calls.push(["reload"]); return true; };
const restoreFrameFocus = (sig) => { calls.push(["restore", sig && sig.sel]); return true; };
let S = { view: { matches: %s }, providers: [] };
const channel = %s;
const sig = { sel: %s, value: "", typed: false, start: null, end: null };
""" % (json.dumps(ch if fresh is None else fresh), 'throw new Error("reread boom");' if getfail else "",
       orders_tail, json.dumps(matches), json.dumps(ch), json.dumps(sig_sel))
        setup += grab("postSaveFocusSig") + grab("saveFirst")
        return self.run_js_async(setup, """
await saveFirst(channel, %s, sig, postSaveFocusSig(sig), %s, %s);
await new Promise((r) => setTimeout(r, 10));
return calls;""" % (json.dumps(provider), json.dumps(shown), json.dumps(is_add)))

    def test_grid_save_restores_focus_to_the_same_filled_cell_after_reload(self):
        sel = 'tr[data-id="1"] [data-grid-first=""][data-provider="p1"][data-stream="11"]'
        got = self.save_first_run(channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11")), "p1", {}, sel,
                                  shown="11")
        self.assertEqual(got, [
            ["getChannel", 1],
            ["streamOrders", [{"id": 1,
                                "was": [{"provider": "p2", "stream_id": "21"}, {"provider": "p1", "stream_id": "11"}],
                                "streams": [{"provider": "p1", "stream_id": "11"}, {"provider": "p2", "stream_id": "21"}]}]],
            ["toast", "Saved", "Alpha TV plays first on Raccoon Network HD.", "ok", 2500],
            ["reload"],
            ["restore", sel],
        ])

    def test_grid_filled_cell_whose_stream_moved_sends_nothing(self):
        # Another editor put p1/12 ahead of the clicked p1/11: refresh instead of promoting 12.
        sel = 'tr[data-id="1"] [data-grid-first=""][data-provider="p1"][data-stream="11"]'
        page = channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11"), stream("p1", "12"))
        fresh = channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "12"), stream("p1", "11"))
        got = self.save_first_run(page, "p1", {}, sel, fresh=fresh, shown="11")
        self.assertEqual(got, [
            ["getChannel", 1],
            ["toast", "Streams changed", "Raccoon Network HD changed since this page was read. Showing the latest.", "warn"],
            ["reload"],
            ["restore", sel],
        ])

    def test_grid_plus_cell_stale_after_another_edit_sends_nothing(self):
        # The "+" offered p2/22; meanwhile p2/23 became the channel's stream. Adding 22 would bury 23.
        add = 'tr[data-id="2"] [data-grid-add=""][data-provider="p2"][data-stream="22"]'
        page = channel(2, "Cat Courtroom", stream("p1", "11"))
        fresh = channel(2, "Cat Courtroom", stream("p1", "11"), stream("p2", "23"))
        got = self.save_first_run(page, "p2", {"2": {"p2": [{"stream_id": "22", "name": "Cat West"}]}}, add,
                                  fresh=fresh, shown="22", is_add=True)
        self.assertEqual(got, [
            ["getChannel", 2],
            ["toast", "Streams changed", "Cat Courtroom changed since this page was read. Showing the latest.", "warn"],
            ["reload"],
            ["restore", add],
        ])

    def test_plus_save_restores_focus_to_the_new_filled_cell_after_reload(self):
        add = 'tr[data-id="2"] [data-grid-add=""][data-provider="p2"][data-stream="22"]'
        first = 'tr[data-id="2"] [data-grid-first=""][data-provider="p2"][data-stream="22"]'
        got = self.save_first_run(channel(2, "Cat Courtroom", stream("p1", "11")), "p2",
                                  {"2": {"p2": [{"stream_id": "22", "name": "Cat West"}]}}, add,
                                  shown="22", is_add=True)
        self.assertEqual(got, [
            ["getChannel", 2],
            ["streamOrders", [{"id": 2,
                                "was": [{"provider": "p1", "stream_id": "11"}],
                                "streams": [{"provider": "p2", "stream_id": "22"}, {"provider": "p1", "stream_id": "11"}]}]],
            ["toast", "Saved", "Beta IPTV plays first on Cat Courtroom.", "ok", 2500],
            ["reload"],
            ["restore", first],
        ])

    def test_grid_save_without_a_match_says_so_and_sends_nothing(self):
        add = 'tr[data-id="2"] [data-grid-add=""][data-provider="p2"][data-stream="22"]'
        got = self.save_first_run(channel(2, "Cat Courtroom", stream("p1", "11")), "p2", {}, add,
                                  shown="22", is_add=True)
        self.assertEqual(got, [
            ["getChannel", 2],
            ["toast", "No match", "Cat Courtroom has no Beta IPTV stream to move first in its stream order.", "info", 2500],
            ["restore", add],
        ])

    def test_grid_save_already_first_keeps_its_toast_and_sends_nothing(self):
        sel = 'tr[data-id="1"] [data-grid-first=""][data-provider="p1"][data-stream="11"]'
        got = self.save_first_run(channel(1, "Raccoon Network HD", stream("p1", "11"), stream("p2", "21")), "p1", {}, sel,
                                  shown="11")
        self.assertEqual(got, [
            ["getChannel", 1],
            ["toast", "Already first", "Raccoon Network HD already has Alpha TV first in its stream order.", "info", 2500],
            ["restore", sel],
        ])

    def test_grid_save_read_merges_only_streams_not_enabled(self):
        # Round 29: saveFirst plans from the fresh streams, but the fresh record's enabled state
        # must not copy over a toggle confirmed while the read was in flight.
        page = dict(channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11")), enabled=False)
        fresh = dict(channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11")), enabled=True)
        setup = """
const calls = [];
const api = { getChannel: async (id) => JSON.parse(JSON.stringify(%s)),
              streamOrders: async (items) => { calls.push(["streamOrders", items]); return {}; } };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const providerName = (provs, id) => ({ p1: "Alpha TV", p2: "Beta IPTV" })[id] || id;
const reload = async () => { calls.push(["reload"]); return true; };
const restoreFrameFocus = (sig) => { calls.push(["restore", sig && sig.sel]); return true; };
let S = { view: { matches: {} }, providers: [] };
const channel = %s;
const sig = { sel: "[data-grid-first]", value: "", typed: false, start: null, end: null };
""" % (json.dumps(fresh), json.dumps(page))
        setup += grab("postSaveFocusSig") + grab("saveFirst")
        got = self.run_js_async(setup, """
await saveFirst(channel, "p1", sig, postSaveFocusSig(sig), "11", false);
return [channel.enabled, calls];""")
        self.assertEqual(got[0], False)
        self.assertEqual(got[1][0][0], "streamOrders")

    def test_grid_save_told_stale_by_the_server_reloads_and_says_changed(self):
        # The server answers stale (flags moved after our fresh read): reload, warn, restore focus.
        ch = channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11"))
        setup = """
const calls = [];
const api = { getChannel: async (id) => JSON.parse(JSON.stringify(%s)),
              streamOrders: async (items) => { calls.push(["streamOrders", items]); return { updated: [], stale: [1] }; } };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const providerName = (provs, id) => ({ p1: "Alpha TV", p2: "Beta IPTV" })[id] || id;
const reload = async () => { calls.push(["reload"]); return true; };
const restoreFrameFocus = (sig) => { calls.push(["restore", sig && sig.sel]); return true; };
let S = { view: { matches: {} }, providers: [] };
const channel = %s;
const sig = { sel: "[data-grid-first]", value: "", typed: false, start: null, end: null };
""" % (json.dumps(ch), json.dumps(ch))
        setup += grab("postSaveFocusSig") + grab("saveFirst")
        got = self.run_js_async(setup, """
await saveFirst(channel, "p1", sig, postSaveFocusSig(sig), "11", false);
return calls;""")
        self.assertEqual(got[0][0], "streamOrders")
        self.assertIn(["toast", "Channel changed", "Raccoon Network HD changed since this page was read. Showing the latest.", "warn"], got)
        self.assertIn(["reload"], got)
        self.assertEqual(got[-1], ["restore", "[data-grid-first]"])

    def test_preview_picker_choice_is_what_apply_sends(self):
        # Two playable p1 streams and a stored duplicate: picking the second in the preview must send
        # that one first, with each ref once (was keeps the stored duplicate for the stale check).
        setup = """
const calls = [];
const handlers = {};
const applyBtn = { disabled: false, onclick: null };
const check = { checked: true };
const toEl = { textContent: "" };
const el = { addEventListener(n, f) { handlers[n] = f; },
             querySelector: (s) => (s === '[data-uf="0"]' ? check : toEl) };
const api = { getChannel: async (id) => ({ id, streams: [
    {provider: "p2", stream_id: "21", name: "Stream 21"},
    {provider: "p1", stream_id: "11", name: "Stream 11"},
    {provider: "p1", stream_id: "12", name: "Stream 12"},
    {provider: "p1", stream_id: "11", name: "Stream 11"}] }),
  streamOrders: async (items) => { calls.push(items); return { updated: [1], stale: [] }; } };
const busy = async (btn, fn) => { await fn(); };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const providerName = (provs, id) => ({ p1: "Alpha TV", p2: "Beta IPTV" })[id] || id;
const checkHtml = () => "";
const icon = () => "";
const esc = String;
const openModal = () => ({ el, close() { this.closed = true; } });
const $ = () => applyBtn;
const reload = async () => true;
const autoMatch = () => {};
let S = { view: { matches: {} }, providers: [], channels: [] };
""" + grab("useFirstPreview")
        ch = channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11"), stream("p1", "12"), stream("p1", "11"))
        got = self.run_js_async(setup, """
useFirstPreview("p1", %s);
const sel = { dataset: { ufChoice: "0" }, value: "1", closest: () => sel };
handlers.change({ target: { matches: () => false, closest: (s) => (s === "[data-uf-choice]" ? sel : null) } });
await applyBtn.onclick({ currentTarget: applyBtn });
return calls;""" % json.dumps([ch]))
        self.assertEqual(got[0], [{"id": 1,
                                   "was": [{"provider": "p2", "stream_id": "21"}, {"provider": "p1", "stream_id": "11"},
                                           {"provider": "p1", "stream_id": "12"}, {"provider": "p1", "stream_id": "11"}],
                                   "streams": [{"provider": "p1", "stream_id": "12"}, {"provider": "p2", "stream_id": "21"},
                                               {"provider": "p1", "stream_id": "11"}]}])

    def test_side_panel_applies_edits_by_identity_with_compare_and_swap(self):
        # The panel's ops land on the server's current list: a stream disabled elsewhere survives a
        # reorder here, a duplicate resolves to its own occurrence, and every write carries was_streams.
        # The ops are the real orderList's (REV9 was a hand-written stub here, which hid what orderList
        # actually sends): the panel's element keeps every handler, orderList's change/keydown first.
        setup = """
const calls = [];
let stored = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p1", stream_id: "11", name: "A dup", disabled: true },
  { provider: "p2", stream_id: "21", name: "B" },
];
const ch0 = { id: 1, name: "Raccoon", streams: JSON.parse(JSON.stringify(stored)) };
const elHandlers = {};
const itemStub = (k) => ({ getBoundingClientRect: () => ({ top: k * 20, height: 20 }),
  classList: { add() {}, remove() {} } });
const bList = { html: "", set innerHTML(v) { this.html = v; }, get innerHTML() { return this.html; },
  addEventListener() {}, querySelector: () => itemStub(0), querySelectorAll: () => [0, 1, 2].map(itemStub),
  setPointerCapture() {}, releasePointerCapture() {}, classList: { add() {}, remove() {} } };
const $ = (sel) => (sel === "#bList" ? bList : { focus() {} });
const $$ = () => [];
const api = {
  getChannel: async (id) => ({ id: 1, name: "Raccoon", streams: JSON.parse(JSON.stringify(stored)) }),
  updateChannel: async (id, body) => { calls.push(["update", body]); stored = body.streams.map((s) => ({ ...s })); return { id: 1, streams: stored }; },
};
const modalEl = { classList: { add() {} }, parentElement: { classList: { add() {} } },
  addEventListener(n, f) { (elHandlers[n] ||= []).push(f); } };
const openModal = () => ({ el: modalEl, close() {} });
const switchHtml = () => "";
const icon = () => "";
const esc = String;
const fcPill = () => "";
const confirmDialog = async () => true;
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const settleHeld = () => {};
const refreshPendingBar = () => {};
const renderRows = () => {};
const loadView = () => {};
const guideModal = () => {}, editModal = () => {}, lineupModal = () => {}, streamsModal = () => {};
const providerName = (provs, id) => id;
const chById = (id) => ch0;
let S = { providers: [], channels: [ch0], pending: new Map() };
""" + grab("const refKey") + grab("const streamTag") + grab("const streamRefs") + grab("const allDisabled") \
            + grab("const KEEP_ONE") + grab("orderList") + grab("playFirstRefusal") + grab("sidePanel")
        got = self.run_js_async(setup, """
await sidePanel(ch0);
// Enable the disabled copy through orderList's own change handler (its wasDisabled names that copy).
elHandlers.change[0]({ target: { closest: (s) => (s === "[data-boff]" ? { dataset: { boff: "1" }, checked: false } : null) } });
await new Promise((r) => setTimeout(r, 10));
// Alt+Up on B: the real move op (beforeOcc 1, beforeDisabled false) puts B before the second A.
elHandlers.keydown[0]({ target: { closest: (s) => (s === "[data-bdrag]"
  ? { closest: () => ({ dataset: { i: "2" } }) } : null) }, altKey: true, key: "ArrowUp", preventDefault() {} });
await new Promise((r) => setTimeout(r, 10));
return calls;""")
        self.assertEqual(got[0], ["update", {"streams": [{"provider": "p1", "stream_id": "11"},
                                                         {"provider": "p1", "stream_id": "11"},
                                                         {"provider": "p2", "stream_id": "21"}],
                                             "was_streams": [{"provider": "p1", "stream_id": "11"},
                                                             {"provider": "p1", "stream_id": "11", "disabled": True},
                                                             {"provider": "p2", "stream_id": "21"}]}])
        self.assertEqual(got[1][1]["streams"], [{"provider": "p1", "stream_id": "11"},
                                                {"provider": "p2", "stream_id": "21"},
                                                {"provider": "p1", "stream_id": "11"}])

    # The panel with orderList stubbed to hand-written ops (op production itself is covered above with
    # the real orderList): these pin what applyOp does with an op, off the page included.
    PANEL_STUB = """
const calls = [];
let stored = %s;
const ch0 = { id: 1, name: "Raccoon", streams: JSON.parse(JSON.stringify(stored)) };
let opFn = null;
let gate = null, updGate = null, chByIdCalls = 0, settleCalls = 0;
let draftStreams = null, drawCalls = 0, modalCalls = 0, getCalls = 0, origCloseCalls = 0, lastModal = null;
const api = {
  getChannel: async (id) => { getCalls++; return gate ? gate.promise
    : { id: 1, name: "Raccoon", streams: JSON.parse(JSON.stringify(stored)) }; },
  updateChannel: async (id, body) => { calls.push(["update", body]); %s },
};
const orderList = (el, streams, opts) => { opFn = opts.onOp; draftStreams = streams; return () => { drawCalls++; }; };
const openModal = () => { modalCalls++; const handlers = {};
  lastModal = { handlers, el: { classList: { add() {} }, addEventListener(n, f) { handlers[n] = f; }, parentElement: { classList: { add() {} } } },
  close() { origCloseCalls++; this.closed = true; } }; return lastModal; };
const switchHtml = () => "";
const icon = () => "";
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (what, err) => calls.push(["toastError", what, err && err.message]);
const settleHeld = () => { settleCalls++; };
const refreshPendingBar = () => {};
const renderRows = () => {};
const loadView = () => {};
const guideModal = (c) => calls.push(["guideModal", c && c.id]), editModal = (c) => calls.push(["editModal", c && c.id]),
      lineupModal = (ids) => calls.push(["lineupModal", ids]), streamsModal = (c) => calls.push(["streamsModal", c && c.id]);
const providerName = (provs, id) => id;
const chById = (id) => { chByIdCalls++; return ch0; };
let S = { providers: [], channels: [ch0], pending: new Map() };
const refKey = (s) => s.provider + ":" + s.stream_id;
"""

    def panel_setup(self, stored, update_body):
        return (self.PANEL_STUB % (json.dumps(stored), update_body)
                + grab("const streamRefs") + grab("const allDisabled") + grab("const KEEP_ONE") + grab("playFirstRefusal") + grab("sidePanel"))

    def test_side_panel_refuses_an_op_whose_copy_changed_elsewhere(self):
        # CR4: the panel captured the enabled copy of p1/11 (occ 0, wasDisabled false); another editor
        # removed it, so occ 0 is now the disabled copy. The remove must refuse, never land on it.
        stored = [{"provider": "p1", "stream_id": "11", "name": "A dup", "disabled": True},
                  {"provider": "p2", "stream_id": "21", "name": "B"}]
        got = self.run_js_async(self.panel_setup(stored, 'return { id: 1, streams: body.streams };'), """
await sidePanel(ch0);
opFn({ type: "remove", key: "p1:11", occ: 0, wasDisabled: false });
await new Promise((r) => setTimeout(r, 10));
return calls;""")
        self.assertEqual([c for c in got if c[0] == "update"], [])
        self.assertIn(["toast", "Streams changed elsewhere",
                       "That stream changed since the panel opened; showing the latest. Please try the edit again.",
                       "warn"], got)

    def test_side_panel_refuses_an_op_when_a_copy_was_removed_elsewhere(self):
        # Round 8: the remove captured baseCount 2 for p1/11 on a draft [A, B, A] (both A enabled, so
        # the flag alone cannot tell them apart); another editor removed one A meanwhile, so the stored
        # list has one copy and the op refuses instead of landing on the remaining copy.
        a = {"provider": "p1", "stream_id": "11", "name": "A"}
        b = {"provider": "p2", "stream_id": "21", "name": "B"}
        got = self.run_js_async(self.panel_setup([a, b, a], 'return { id: 1, streams: body.streams };'), """
await sidePanel(ch0);
stored = [{ provider: "p2", stream_id: "21", name: "B" }, { provider: "p1", stream_id: "11", name: "A" }];
opFn({ type: "remove", key: "p1:11", occ: 0, wasDisabled: false, baseCount: 2 });
await new Promise((r) => setTimeout(r, 10));
return calls;""")
        self.assertEqual([c for c in got if c[0] == "update"], [])
        self.assertIn(["toast", "Streams changed elsewhere",
                       "That stream changed since the panel opened; showing the latest. Please try the edit again.",
                       "warn"], got)

    def test_side_panel_refuses_a_duplicate_op_when_the_stored_order_moved(self):
        # Round 9: same copies, same flags, different order. The op was captured on [A, B, A, C]
        # (baseCount 2, baseSig its signature); the stored list is [B, A, C, A], so occ 1 may name
        # the other copy and the disable refuses. Unchanged, it disables that copy.
        a = {"provider": "p1", "stream_id": "11", "name": "A"}
        b = {"provider": "p2", "stream_id": "21", "name": "B"}
        c = {"provider": "p1", "stream_id": "31", "name": "C"}
        op = '{ type: "disable", key: "p1:11", occ: 1, wasDisabled: false, baseCount: 2, ' \
             'baseSig: "p1:11,p2:21,p1:11,p1:31", disabled: true }'
        refused = self.run_js_async(self.panel_setup([b, a, c, a], 'stored = body.streams; return { id: 1, streams: body.streams };'), """
await sidePanel(ch0);
opFn(%s);
await new Promise((r) => setTimeout(r, 10));
return calls;""" % op)
        self.assertEqual([x for x in refused if x[0] == "update"], [])
        self.assertIn(["toast", "Streams changed elsewhere",
                       "That stream changed since the panel opened; showing the latest. Please try the edit again.",
                       "warn"], refused)
        saved = self.run_js_async(self.panel_setup([a, b, a, c], 'stored = body.streams; return { id: 1, streams: body.streams };'), """
await sidePanel(ch0);
opFn(%s);
await new Promise((r) => setTimeout(r, 10));
return [calls, stored];""" % op)
        self.assertEqual(saved[0], [["update", {
            "streams": [{"provider": "p1", "stream_id": "11"}, {"provider": "p2", "stream_id": "21"},
                        {"provider": "p1", "stream_id": "11", "disabled": True},
                        {"provider": "p1", "stream_id": "31"}],
            "was_streams": [{"provider": "p1", "stream_id": "11"}, {"provider": "p2", "stream_id": "21"},
                            {"provider": "p1", "stream_id": "11"}, {"provider": "p1", "stream_id": "31"}]}]])
        self.assertEqual(saved[1][2], {"provider": "p1", "stream_id": "11", "disabled": True})

    def test_side_panel_first_op_puts_the_stream_at_the_head_of_the_stored_list(self):
        # Round 9: a "first" op captured on [A, B, C] lands C at the head of the stored [B, A, C]
        # (baseCount 1, so the moved signature does not refuse it), not beside the old head A.
        a = {"provider": "p1", "stream_id": "11", "name": "A"}
        b = {"provider": "p2", "stream_id": "21", "name": "B"}
        c = {"provider": "p1", "stream_id": "31", "name": "C"}
        got = self.run_js_async(self.panel_setup([b, a, c], 'return { id: 1, streams: body.streams };'), """
await sidePanel(ch0);
opFn({ type: "first", key: "p1:31", occ: 0, wasDisabled: false, baseCount: 1,
       baseSig: "p1:11,p2:21,p1:31" });
await new Promise((r) => setTimeout(r, 10));
return calls;""")
        self.assertEqual(got, [["update", {
            "streams": [{"provider": "p1", "stream_id": "31"}, {"provider": "p2", "stream_id": "21"},
                        {"provider": "p1", "stream_id": "11"}],
            "was_streams": [{"provider": "p2", "stream_id": "21"}, {"provider": "p1", "stream_id": "11"},
                            {"provider": "p1", "stream_id": "31"}]}]])

    def test_side_panel_first_op_refuses_a_stream_whose_provider_was_switched_off(self):
        # Round 10: the Play-first button is not offered for a provider_off stream, but the
        # provider may have been switched off since the panel opened: applyOp refuses with its
        # own toast (and a rebuild), sending no update, instead of saving it first.
        a = {"provider": "p1", "stream_id": "11", "name": "A"}
        off = {"provider": "p2", "stream_id": "21", "name": "B", "provider_off": True}
        got = self.run_js_async(self.panel_setup([a, off], 'return { id: 1, streams: body.streams };'), """
await sidePanel(ch0);
opFn({ type: "first", key: "p2:21", occ: 0, wasDisabled: false, baseCount: 1,
       baseSig: "p1:11,p2:21" });
await new Promise((r) => setTimeout(r, 10));
return calls;""")
        self.assertEqual([c for c in got if c[0] == "update"], [])
        self.assertEqual(got, [["toast", "Provider switched off",
                                "That stream will not play first while its provider is off; showing the latest.",
                                "warn"]])

    def test_side_panel_move_checks_the_anchor_copies_count(self):
        # Round 8: the move's anchor count is taken after the moved stream is removed. On [A, B, A]
        # moving B before the first A carries beforeCount 2 and saves; on a stored [B, A] (one A gone
        # elsewhere) the count is 1, so the same op refuses and sends nothing.
        a = {"provider": "p1", "stream_id": "11", "name": "A"}
        b = {"provider": "p2", "stream_id": "21", "name": "B"}
        op = '{ type: "move", key: "p2:21", occ: 0, wasDisabled: false, baseCount: 1, ' \
             'beforeKey: "p1:11", beforeOcc: 0, beforeCount: 2 }'
        saved = self.run_js_async(self.panel_setup([a, b, a], 'return { id: 1, streams: body.streams };'), """
await sidePanel(ch0);
opFn(%s);
await new Promise((r) => setTimeout(r, 10));
return calls;""" % op)
        self.assertEqual(saved, [["update", {
            "streams": [{"provider": "p2", "stream_id": "21"}, {"provider": "p1", "stream_id": "11"},
                        {"provider": "p1", "stream_id": "11"}],
            "was_streams": [{"provider": "p1", "stream_id": "11"}, {"provider": "p2", "stream_id": "21"},
                            {"provider": "p1", "stream_id": "11"}]}]])
        refused = self.run_js_async(self.panel_setup([b, a], 'return { id: 1, streams: body.streams };'), """
await sidePanel(ch0);
opFn(%s);
await new Promise((r) => setTimeout(r, 10));
return calls;""" % op)
        self.assertEqual([c for c in refused if c[0] == "update"], [])
        self.assertIn(["toast", "Streams changed elsewhere",
                       "The stream this one was moving beside changed since the panel opened; showing the latest. "
                       "Please try the edit again.", "warn"], refused)

    def test_side_panel_409_from_the_save_refuses_and_rebuilds_from_the_fresh_read(self):
        # RevEngine8: the list moves between applyOp's read and its save, so updateChannel answers 409.
        # The panel re-reads, refuses with the changed-elsewhere toast (never the generic save-error
        # toast) and rebuilds its draft from the fresh list V2; a following edit then applies on V2,
        # whose refs are its was_streams base. Real orderList: its change handler makes the edits and
        # its redraw (bList.innerHTML) shows the rebuilt draft.
        v1 = [{"provider": "p1", "stream_id": "11", "name": "A"},
              {"provider": "p2", "stream_id": "21", "name": "B"}]
        v2 = [{"provider": "p1", "stream_id": "11", "name": "A"},
              {"provider": "p2", "stream_id": "21", "name": "B"},
              {"provider": "p2", "stream_id": "22", "name": "Cextra"}]
        setup = """
const calls = [];
let gets = 0;
const v1 = %s, v2 = %s;
const ch0 = { id: 1, name: "Raccoon", streams: JSON.parse(JSON.stringify(v1)) };
const elHandlers = {};
const itemStub = (k) => ({ getBoundingClientRect: () => ({ top: k * 20, height: 20 }),
  classList: { add() {}, remove() {} } });
const bList = { html: "", set innerHTML(v) { this.html = v; }, get innerHTML() { return this.html; },
  addEventListener() {}, querySelector: () => itemStub(0), querySelectorAll: () => [0, 1, 2].map(itemStub),
  setPointerCapture() {}, releasePointerCapture() {}, classList: { add() {}, remove() {} } };
const $ = (sel) => (sel === "#bList" ? bList : { focus() {} });
const $$ = () => [];
const api = {
  getChannel: async (id) => { gets++; const list = gets >= 3 ? v2 : v1;
    return { id: 1, name: "Raccoon", streams: JSON.parse(JSON.stringify(list)) }; },
  updateChannel: async (id, body) => { calls.push(["update", body]);
    if (calls.filter((c) => c[0] === "update").length === 1) { const e = new Error("conflict"); e.status = 409; throw e; }
    return { id: 1, streams: body.streams }; },
};
const modalEl = { classList: { add() {} }, parentElement: { classList: { add() {} } },
  addEventListener(n, f) { (elHandlers[n] ||= []).push(f); } };
const openModal = () => ({ el: modalEl, close() {} });
const switchHtml = () => "";
const icon = () => "";
const esc = String;
const fcPill = () => "";
const confirmDialog = async () => true;
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (what, err) => calls.push(["toastError", what, err && err.message]);
const settleHeld = () => {};
const refreshPendingBar = () => {};
const renderRows = () => {};
const loadView = () => {};
const guideModal = () => {}, editModal = () => {}, lineupModal = () => {}, streamsModal = () => {};
const providerName = (provs, id) => id;
const chById = (id) => ch0;
const off = (i) => ({ target: { closest: (s) => (s === "[data-boff]" ? { dataset: { boff: String(i) }, checked: true } : null) } });
let S = { providers: [], channels: [ch0], pending: new Map() };
""" % (json.dumps(v1), json.dumps(v2)) + grab("const refKey") + grab("const streamTag") + grab("const streamRefs") \
            + grab("const allDisabled") + grab("const KEEP_ONE") + grab("orderList") + grab("playFirstRefusal") + grab("sidePanel")
        got, after409_html, _final_html = self.run_js_async(setup, """
await sidePanel(ch0);
elHandlers.change[0](off(0));
await new Promise((r) => setTimeout(r, 20));
const after409 = bList.innerHTML;
elHandlers.change[0](off(1));
await new Promise((r) => setTimeout(r, 20));
return [calls, after409, bList.innerHTML];""")
        self.assertIn("Cextra", after409_html)   # the rebuild drew V2, with the stream added elsewhere
        self.assertIn(["toast", "Streams changed elsewhere",
                       "That stream changed since the panel opened; showing the latest. Please try the edit again.",
                       "warn"], got)
        self.assertEqual([c for c in got if c[0] == "toastError" and c[1] == "Could not save streams"], [])
        updates = [c[1] for c in got if c[0] == "update"]
        self.assertEqual(len(updates), 2)
        self.assertEqual(updates[0], {"streams": [{"provider": "p1", "stream_id": "11", "disabled": True},
                                                  {"provider": "p2", "stream_id": "21"}],
                                      "was_streams": [{"provider": "p1", "stream_id": "11"},
                                                      {"provider": "p2", "stream_id": "21"}]})
        self.assertEqual(updates[1], {"streams": [{"provider": "p1", "stream_id": "11"},
                                                  {"provider": "p2", "stream_id": "21", "disabled": True},
                                                  {"provider": "p2", "stream_id": "22"}],
                                      "was_streams": [{"provider": "p1", "stream_id": "11"},
                                                      {"provider": "p2", "stream_id": "21"},
                                                      {"provider": "p2", "stream_id": "22"}]})

    def test_side_panel_saves_an_edit_after_the_page_was_left(self):
        # REV7: the queued edit still saves when the user left the page while it waited; only the
        # page-state touches are skipped (chById never consulted, nothing settled, ch0 untouched).
        stored = [{"provider": "p1", "stream_id": "11", "name": "A", "disabled": True},
                  {"provider": "p2", "stream_id": "21", "name": "B"}]
        got = self.run_js_async(self.panel_setup(stored, 'return { id: 1, streams: body.streams };'), """
await sidePanel(ch0);
let resolveGate;
gate = { promise: new Promise((r) => { resolveGate = r; }) };
opFn({ type: "disable", key: "p1:11", occ: 0, wasDisabled: true, disabled: false });
S = {};   // a new page state, not null: only the identity check rejects this completion (Round 20)
resolveGate({ id: 1, name: "Raccoon", streams: [
  { provider: "p1", stream_id: "11", name: "A", disabled: true },
  { provider: "p2", stream_id: "21", name: "B" },
  { provider: "p2", stream_id: "22", name: "C" }] });
await new Promise((r) => setTimeout(r, 20));
return [calls, ch0.streams.map((s) => s.stream_id), chByIdCalls, settleCalls];""")
        self.assertEqual(got[0], [["update", {
            "streams": [{"provider": "p1", "stream_id": "11"}, {"provider": "p2", "stream_id": "21"},
                        {"provider": "p2", "stream_id": "22"}],
            "was_streams": [{"provider": "p1", "stream_id": "11", "disabled": True},
                            {"provider": "p2", "stream_id": "21"}, {"provider": "p2", "stream_id": "22"}]}]])
        self.assertEqual(got[1:], [["11", "21"], 0, 0])

    def test_side_panel_save_failure_toasts_after_the_page_was_left(self):
        # REV4: a failed save is said out loud even off the page (the draft had shown the edit);
        # the rebuild into page state is still skipped.
        stored = [{"provider": "p1", "stream_id": "11", "name": "A", "disabled": True},
                  {"provider": "p2", "stream_id": "21", "name": "B"}]
        got = self.run_js_async(self.panel_setup(stored, 'throw new Error("boom");'), """
await sidePanel(ch0);
let resolveGate;
gate = { promise: new Promise((r) => { resolveGate = r; }) };
opFn({ type: "disable", key: "p1:11", occ: 0, wasDisabled: true, disabled: false });
S = {};   // a new page state, not null: only the identity check rejects this completion (Round 20)
resolveGate({ id: 1, name: "Raccoon", streams: JSON.parse(JSON.stringify(stored)) });
await new Promise((r) => setTimeout(r, 20));
return calls;""")
        self.assertEqual([c[0] for c in got], ["update", "toastError"])
        self.assertEqual(got[1], ["toastError", "Could not save streams", "boom"])

    def test_streams_modal_save_response_does_not_touch_a_later_visit(self):
        # Round 31: leaving and returning while Save is pending: the response lands on the new
        # visit's channel record in the old code. The save itself still completes server-side.
        setup = """
const calls = [];
const handlers = {};
const saveBtn = { onclick: null };
const searchQ = { value: "", addEventListener() {} };
const resBox = { innerHTML: "" };
const provSel = { value: "", addEventListener() {} };
const allBox = { checked: false, addEventListener() {} };
const $ = (sel) => ({ "#bQ": searchQ, "#bRes": resBox, "#bSugg": resBox, "#bProv": provSel,
  "#bAll": allBox, "#bConflict": { hidden: true }, "[data-save]": saveBtn })[sel] || null;
const modalEl = { addEventListener(n, f) { handlers[n] = f; }, querySelector: () => null, querySelectorAll: () => [] };
const openModal = () => ({ el: modalEl, close() { calls.push(["close"]); } });
const orderList = () => () => {};
let releaseUpdate;
const api = {
  streams: async () => ({ items: [] }),
  getChannel: async (id) => ({ id: 1, streams: [{ provider: "p1", stream_id: "99" }] }),
  updateChannel: async (id, body) => { calls.push(["update", body]);
    return new Promise((r) => { releaseUpdate = r; }); },
};
const normalizePage = () => ({ items: [], total: 0 });
const debounce = () => () => {};
const busy = async (btn, fn) => { await fn(); };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const esc = String; const icon = () => ""; const logo = () => ""; const cached = (x) => x; const pct = () => 0;
const onProviders = () => [];
const switchHtml = () => "";
const providerName = () => "Prov";
const settleHeld = () => calls.push(["settleHeld"]);
const renderFrame = () => calls.push(["renderFrame"]);
const loadView = () => calls.push(["loadView"]);
const chById = (id) => S.channels.find((c) => c.id === id);
let S = { channels: [{ id: 1, streams: [{ provider: "p1", stream_id: "11" }] }], pending: new Map(), providers: [] };
""" + grab("const refKey") + grab("const streamRefs") + grab("const allDisabled") + grab("const KEEP_ONE") \
            + grab("streamsModal")
        got = self.run_js_async(setup, """
streamsModal({ id: 1, name: "Raccoon", streams: [{ provider: "p1", stream_id: "11", name: "A" }] });
const pending = saveBtn.onclick({ currentTarget: saveBtn });
S = { channels: [{ id: 1, streams: [{ provider: "p1", stream_id: "99" }] }], pending: new Map(), providers: [] };
releaseUpdate({ id: 1, streams: [{ provider: "p1", stream_id: "11" }] });
await pending;
return [S.channels[0].streams.map((s) => s.stream_id), calls];""")
        self.assertEqual(got, [["99"], [
            ["update", {"streams": [{"provider": "p1", "stream_id": "11"}],
                        "was_streams": [{"provider": "p1", "stream_id": "11"}]}],
            ["toast", "Streams saved", "Raccoon", "ok", 2500],
            ["close"]]])

    def test_streams_modal_409_keeps_the_draft_until_current_is_loaded(self):
        # CR6: a 409 shows the callout and locks Save; only loading the current streams (which resets
        # the compare-and-swap base) lets Save through, now against the fresh list.
        setup = """
const calls = [];
const handlers = {};
const box = { hidden: true };
const saveBtn = { onclick: null };
const searchQ = { value: "", addEventListener() {} };
const resBox = { innerHTML: "" };
const provSel = { value: "", addEventListener() {} };
const allBox = { checked: false, addEventListener() {} };
const $ = (sel) => ({ "#bQ": searchQ, "#bRes": resBox, "#bSugg": resBox, "#bProv": provSel,
  "#bAll": allBox, "#bConflict": box, "[data-save]": saveBtn })[sel] || null;
const modalEl = { addEventListener(n, f) { handlers[n] = f; }, querySelector: () => null, querySelectorAll: () => [] };
const openModal = () => ({ el: modalEl, close() { calls.push(["close"]); } });
let draftStreams = null;
const orderList = (el, streams) => { draftStreams = streams; return () => {}; };
let updates = 0;
const fresh = [{ provider: "p1", stream_id: "99", name: "Fresh" }];
const api = {
  streams: async () => ({ items: [] }),
  getChannel: async (id) => { calls.push(["getChannel", id]); return { id: 1, name: "Raccoon", streams: JSON.parse(JSON.stringify(fresh)) }; },
  updateChannel: async (id, body) => { updates++; calls.push(["update", updates, body]);
    if (updates === 1) { const e = new Error("conflict"); e.status = 409; throw e; }
    return { id: 1, streams: body.streams }; },
};
const normalizePage = () => ({ items: [], total: 0 });
const debounce = () => () => {};
const busy = async (btn, fn) => { await fn(); };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const esc = String; const icon = () => ""; const logo = () => ""; const cached = (x) => x; const pct = () => 0;
const onProviders = () => [];
const switchHtml = () => "";
const providerName = () => "Prov";
const settleHeld = () => {}; const renderFrame = () => {}; const loadView = () => {};
const chById = (id) => null;
let S = { pending: new Map(), providers: [] };
""" + grab("const refKey") + grab("const streamRefs") + grab("const allDisabled") + grab("const KEEP_ONE") \
            + grab("streamsModal")
        got = self.run_js_async(setup, """
streamsModal({ id: 1, name: "Raccoon", streams: [{ provider: "p1", stream_id: "11", name: "A" }] });
// Round 20: an unsaved edit sits in the draft before the 409, and must still be there after it
// (a handler that discards the draft on conflict would pass the old assertions on the pristine list).
draftStreams.push({ provider: "p1", stream_id: "12", name: "Edited" });
await saveBtn.onclick({ currentTarget: saveBtn });
const after409 = [box.hidden, updates, draftStreams.map((s) => s.stream_id)];
await saveBtn.onclick({ currentTarget: saveBtn });   // refused while the conflict stands
const refused = updates;
const loadBtn = {};
handlers.click({ target: { closest: (s) => (s === "[data-bload-current]" ? loadBtn : null) } });
await new Promise((r) => setTimeout(r, 10));
const afterLoad = [box.hidden, calls.filter((c) => c[0] === "getChannel").length];
await saveBtn.onclick({ currentTarget: saveBtn });
return [calls, after409, refused, afterLoad, updates];""")
        calls, after409, refused, afterLoad, updates = got
        self.assertEqual(after409, [False, 1, ["11", "12"]])     # callout shown, one attempt, edited draft kept
        self.assertEqual(refused, 1)               # Save refused: no second update went out
        self.assertEqual(afterLoad, [True, 1])     # current loaded once, callout hidden again
        self.assertEqual(updates, 2)
        sent = [c[2] for c in calls if c[0] == "update"]
        self.assertEqual(sent[0]["was_streams"], [{"provider": "p1", "stream_id": "11"}])
        self.assertEqual(sent[0]["streams"], [{"provider": "p1", "stream_id": "11"}, {"provider": "p1", "stream_id": "12"}])   # the edited draft was sent
        self.assertEqual(sent[1]["was_streams"], [{"provider": "p1", "stream_id": "99"}])   # the fresh base
        self.assertEqual(sent[1]["streams"], [{"provider": "p1", "stream_id": "99"}])
        self.assertIn(["toast", "Streams changed elsewhere",
                       "Your draft was not saved. Load the current streams to continue.", "warn"], calls)
        self.assertIn(["toast", "Streams changed elsewhere",
                       "Load the current streams above before saving.", "warn"], calls)

    def test_catalog_list_restores_focus_to_select_this_page(self):
        # CR7: focus on the list header's Select-this-page box survives the rerender (the rows are
        # rebuilt), landing on its replacement rather than falling back to the search box.
        setup = """
const list = { innerHTML: "", contains: (x) => x === activeBox, classList: { toggle() {} },
  querySelector: (s) => (s === "[data-cat-all]" ? newBox : null) };
const foot = { innerHTML: "", contains: () => false };
const tot = { textContent: "" };
const catQ = { focused: false, focus() { this.focused = true; } };
const newBox = { focused: false, focus() { this.focused = true; } };
const activeBox = { dataset: {}, hasAttribute: (n) => n === "data-cat-all", closest: () => null };
const $ = (sel) => ({ "#catList": list, "#catFoot": foot, "#catTotal": tot, "#catQ": catQ })[sel] || null;
const root = {};
const checkHtml = () => "";
const logo = () => ""; const cached = (x) => x;
const icon = () => "";
const esc = String;
const fmtInt = String;
const PER_PAGE = 100;
const providerName = () => "Prov";
let S = { cat: { items: [{ provider: "p1", stream_id: "11", name: "A", channels: [] }], total: 1,
  selected: new Map(), loading: false, error: null, offset: 0, q: "" }, providers: [] };
document.activeElement = activeBox;
""" + grab("const refKey") + grab("const fcPill") + grab("renderCatalogList")
        got = self.run_js(setup, """
renderCatalogList();
return [newBox.focused, catQ.focused];""")
        self.assertEqual(got, [True, False])

    def test_wire_catalog_renders_an_error_state_with_no_items(self):
        # Round 8: with no items and nothing loading, an error alone still renders the list (its
        # message and Retry button), instead of leaving the panel blank until the next search.
        setup = """
const list = { html: "", set innerHTML(v) { this.html = v; }, get innerHTML() { return this.html; },
  contains: () => false, querySelector: () => null, addEventListener() {},
  classList: { toggle() {} } };
const foot = { html: "", set innerHTML(v) { this.html = v; }, get innerHTML() { return this.html; },
  contains: () => false, querySelector: () => null };
const tot = { textContent: "" };
const catQ = { value: "" };
const $ = (sel) => ({ "#catList": list, "#catFoot": foot, "#catTotal": tot, "#catQ": catQ })[sel] || null;
const root = {};
const debounce = () => () => {};
const checkHtml = () => "";
const logo = () => ""; const cached = (x) => x;
const icon = () => "";
const esc = String;
const fmtInt = String;
const PER_PAGE = 100;
const providerName = () => "Prov";
let S = { cat: { open: true, error: "boom", items: [], loading: false, total: 0, offset: 0, q: "",
                 selected: new Map() }, providers: [] };
""" + grab("const refKey") + grab("const fcPill") + grab("wireCatalog") + grab("renderCatalogList")
        html = self.run_js(setup, """
wireCatalog();
return list.innerHTML;""")
        self.assertIn("boom", html)
        self.assertIn("Retry", html)
        # Round 10: Retry carries data-act="cat-retry" so focus restore names this button.
        self.assertIn('data-act="cat-retry"', html)

    def test_catalog_filters_rerender_restores_focus_to_the_same_select(self):
        # The group load replaces the filter selects mid-tabbing: focus returns to the same select,
        # and when focus was elsewhere nothing is moved (never yanked to the search box).
        setup = """
const log = [];
let inside = true;
const activeSel = { hasAttribute: (n) => n === "data-cat-provider" };
const newSel = { focus() { log.push("provider"); } };
const f = { html: "", set innerHTML(v) { this.html = v; }, contains: (x) => inside && x === activeSel,
  querySelector: (s) => (s === "[data-cat-provider]" ? newSel : null) };
const catQ = { focus() { log.push("search"); } };
const $ = (sel) => (sel === "#catFilters" ? f : sel === "#catQ" ? catQ : null);
const root = {};
const esc = String;
const onProviders = () => [];
let S = { cat: { provider: "p1", group: "", groups: [] }, providers: [] };
document.activeElement = activeSel;
""" + grab("catalogFiltersHtml") + grab("renderCatalogFilters")
        got = self.run_js(setup, """
renderCatalogFilters();
const first = [...log];
log.length = 0; inside = false;
renderCatalogFilters();
return [first, log];""")
        self.assertEqual(got, [["provider"], []])

    def test_grid_save_failure_restores_the_clicked_cell_and_reloads_nothing(self):
        sel = 'tr[data-id="1"] [data-grid-first=""][data-provider="p1"][data-stream="11"]'
        got = self.save_first_run(channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11")), "p1", {}, sel,
                                  fail=True, shown="11")
        self.assertEqual(got, [
            ["getChannel", 1],
            ["streamOrders", [{"id": 1,
                                "was": [{"provider": "p2", "stream_id": "21"}, {"provider": "p1", "stream_id": "11"}],
                                "streams": [{"provider": "p1", "stream_id": "11"}, {"provider": "p2", "stream_id": "21"}]}]],
            ["toastError", "Could not save the new first stream", "boom"],
            ["restore", sel],
        ])

    def test_grid_save_channel_reread_failure_toasts_the_real_error_and_restores_the_cell(self):
        # The re-read fails: toastError gets the original error (not a generic wrapper), focus returns
        # to the clicked cell after a tick, and nothing is sent or reloaded.
        sel = 'tr[data-id="1"] [data-grid-first=""][data-provider="p1"][data-stream="11"]'
        got = self.save_first_run(channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11")), "p1", {}, sel,
                                  shown="11", getfail=True)
        self.assertEqual(got[0], ["getChannel", 1])
        errors = [c for c in got if c[0] == "toastError"]
        self.assertEqual(len(errors), 1)
        self.assertEqual(errors[0][2], "reread boom")
        self.assertEqual([c for c in got if c[0] == "streamOrders"], [])
        self.assertEqual(got[-1], ["restore", sel])

    def test_grid_save_told_stale_restores_the_clicked_plus_cell_first(self):
        # The server answers stale after our read: nothing was saved, so focus goes back to the clicked
        # "+" cell first (after the reload), not to the filled cell it would have become.
        add = 'tr[data-id="2"] [data-grid-add=""][data-provider="p2"][data-stream="22"]'
        got = self.save_first_run(channel(2, "Cat Courtroom", stream("p1", "11")), "p2",
                                  {"2": {"p2": [{"stream_id": "22", "name": "Cat West"}]}}, add,
                                  shown="22", is_add=True, stale=True)
        self.assertEqual([c[0] for c in got], ["getChannel", "streamOrders", "toast", "reload", "restore"])
        self.assertEqual(got[2], ["toast", "Channel changed",
                                  "Cat Courtroom changed since this page was read. Showing the latest.", "warn"])
        self.assertEqual(got[-1], ["restore", add])

    def test_grid_plus_cell_is_stale_when_the_channel_gained_any_stream_from_that_provider(self):
        # The "+" offered p1/28; since the page was read the channel gained a disabled p1/99. Adding 28
        # would bury it unseen, so: nothing sent, refresh, focus back on the clicked cell.
        add = 'tr[data-id="1"] [data-grid-add=""][data-provider="p1"][data-stream="28"]'
        page = channel(1, "Raccoon Network HD", stream("p2", "21"))
        fresh = channel(1, "Raccoon Network HD", stream("p1", "99", disabled=True), stream("p2", "21"))
        got = self.save_first_run(page, "p1", {"1": {"p1": [{"stream_id": "28", "name": "West"}]}}, add,
                                  fresh=fresh, shown="28", is_add=True)
        self.assertEqual(got, [
            ["getChannel", 1],
            ["toast", "Streams changed", "Raccoon Network HD changed since this page was read. Showing the latest.", "warn"],
            ["reload"],
            ["restore", add],
        ])

    def test_grid_save_left_the_page_during_reread_does_not_assign_the_page_copy(self):
        # The user leaves while the re-read is in flight: the fresh copy is not assigned into the page's
        # channel, and nothing is toasted or sent.
        page = channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11"))
        fresh = channel(1, "Raccoon Network HD", stream("p1", "99"))
        setup = """
const calls = [];
const page = %s;
const fresh = %s;
let resolveGet;
const gate = new Promise((r) => { resolveGet = r; });
const api = { getChannel: async (id) => { calls.push(["getChannel", id]); return gate; },
              streamOrders: async (items) => { calls.push(["streamOrders", items]); return {}; } };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const providerName = (provs, id) => ({ p1: "Alpha TV", p2: "Beta IPTV" })[id] || id;
const reload = async () => { calls.push(["reload"]); return true; };
const restoreFrameFocus = (sig) => { calls.push(["restore", sig && sig.sel]); return true; };
let S = { view: { matches: {} }, providers: [] };
const sig = { sel: "[data-grid-first]", value: "", typed: false, start: null, end: null };
""" % (json.dumps(page), json.dumps(fresh)) + grab("postSaveFocusSig") + grab("saveFirst")
        got = self.run_js_async(setup, """
const done = saveFirst(page, "p1", sig, postSaveFocusSig(sig), "11", false);
S = {};   // a new page state, not null: only the identity check rejects this completion (Round 20)
resolveGet(JSON.parse(JSON.stringify(fresh)));
await done;
await new Promise((r) => setTimeout(r, 10));
return [calls, page.streams.map((s) => s.stream_id)];""")
        self.assertEqual(got, [[["getChannel", 1]], ["21", "11"]])

    def test_grid_save_left_the_page_during_the_save_does_not_reload(self):
        # Leaving during the save: when the save resolves the page state is gone, so no reload follows it.
        ch = channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11"))
        setup = """
const calls = [];
let resolveOrders;
const gate = new Promise((r) => { resolveOrders = r; });
const api = { getChannel: async (id) => JSON.parse(JSON.stringify(%s)),
              streamOrders: async (items) => { calls.push(["streamOrders", items]); return gate; } };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const providerName = (provs, id) => ({ p1: "Alpha TV", p2: "Beta IPTV" })[id] || id;
const reload = async () => { calls.push(["reload"]); return true; };
const restoreFrameFocus = (sig) => { calls.push(["restore", sig && sig.sel]); return true; };
let S = { view: { matches: {} }, providers: [] };
const channel = %s;
const sig = { sel: "[data-grid-first]", value: "", typed: false, start: null, end: null };
""" % (json.dumps(ch), json.dumps(ch)) + grab("postSaveFocusSig") + grab("saveFirst")
        got = self.run_js_async(setup, """
const done = saveFirst(channel, "p1", sig, postSaveFocusSig(sig), "11", false);
await new Promise((r) => setTimeout(r, 10));
S = {};   // a new page state, not null: only the identity check rejects this completion (Round 20)
resolveOrders({ updated: [1], stale: [] });
await done;
await new Promise((r) => setTimeout(r, 10));
return calls.map((c) => c[0]);""")
        self.assertEqual(got[0], "streamOrders")
        self.assertNotIn("reload", got)

    def _grid_save_left_the_page_run(self, reject):
        # saveFirst with a deferred streamOrders save: the user flips S away while the save is in
        # flight, then the save settles. Adapted from test_grid_save_left_the_page_during_the_save_
        # does_not_reload above; settleOrders can reject as well as resolve.
        ch = channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11"))
        setup = """
const calls = [];
let settleOrders;
const gate = new Promise((resolve, reject) => { settleOrders = { resolve, reject }; });
const api = { getChannel: async (id) => JSON.parse(JSON.stringify(%s)),
              streamOrders: async (items) => { calls.push(["streamOrders", items]); return gate; } };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const providerName = (provs, id) => ({ p1: "Alpha TV", p2: "Beta IPTV" })[id] || id;
const reload = async () => { calls.push(["reload"]); return true; };
const restoreFrameFocus = (sig) => { calls.push(["restore", sig && sig.sel]); return true; };
let S = { view: { matches: {} }, providers: [] };
const channel = %s;
const sig = { sel: "[data-grid-first]", value: "", typed: false, start: null, end: null };
""" % (json.dumps(ch), json.dumps(ch)) + grab("postSaveFocusSig") + grab("saveFirst")
        settle = 'settleOrders.reject(new Error("boom"));' if reject else 'settleOrders.resolve({ updated: [1], stale: [] });'
        return self.run_js_async(setup, """
const done = saveFirst(channel, "p1", sig, postSaveFocusSig(sig), "11", false);
await new Promise((r) => setTimeout(r, 10));
S = {};   // a new page state, not null: only the identity check rejects this completion (Round 20)
%s
await done;
await new Promise((r) => setTimeout(r, 10));
return calls.map((c) => c[0]);""" % settle)

    def test_grid_save_left_the_page_during_the_save_shows_no_saved_toast(self):
        # RevEngine round 11 #3: leaving during the save suppresses the "Saved" toast (and any
        # toastError, reload or restore) on whatever page the user has moved to, not only the reload.
        got = self._grid_save_left_the_page_run(reject=False)
        self.assertEqual(got, ["streamOrders"])

    def test_grid_save_left_the_page_during_the_save_shows_no_error_toast(self):
        # RevEngine round 11 #3: leaving during the save also suppresses the failure toastError.
        got = self._grid_save_left_the_page_run(reject=True)
        self.assertEqual(got, ["streamOrders"])

    def test_use_first_preview_left_the_page_during_apply_does_not_reload(self):
        # Apply is in flight when the user leaves: the save resolving must not close, toast or reload.
        ch = channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11"))
        setup = """
const calls = [];
let resolveOrders;
const gate = new Promise((r) => { resolveOrders = r; });
const handlers = {};
const applyBtn = { disabled: false, onclick: null };
const check = { checked: true };
const el = { addEventListener(n, f) { handlers[n] = f; },
             querySelector: (s) => (s === '[data-uf="0"]' ? check : null) };
const storedStreams = [{provider: "p2", stream_id: "21", name: "Stream 21"}, {provider: "p1", stream_id: "11", name: "Stream 11"}];
const api = { getChannel: async (id) => ({ id, streams: JSON.parse(JSON.stringify(storedStreams)) }),
              streamOrders: async (items) => { calls.push(["streamOrders", items]); return gate; } };
const busy = async (btn, fn) => { await fn(); };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const providerName = (provs, id) => ({ p1: "Alpha TV", p2: "Beta IPTV" })[id] || id;
const checkHtml = () => "";
const icon = () => "";
const esc = String;
const openModal = () => ({ el, close() { calls.push(["close"]); } });
const $ = () => applyBtn;
const reload = async () => { calls.push(["reload"]); return true; };
const autoMatch = () => {};
let S = { view: { matches: {} }, providers: [], channels: [] };
""" + grab("useFirstPreview")
        got = self.run_js_async(setup, """
useFirstPreview("p1", %s);
const done = applyBtn.onclick({ currentTarget: applyBtn });
await new Promise((r) => setTimeout(r, 10));
S = {};   // a new page state, not null: only the identity check rejects this completion (Round 20)
resolveOrders({ updated: [1], stale: [] });
await done;
await new Promise((r) => setTimeout(r, 10));
return calls.map((c) => c[0]);""" % json.dumps([ch]))
        self.assertEqual(got, ["streamOrders"])

    def test_explicit_tab_click_keeps_the_clicked_tab(self):
        # Round 8: onClick is real, with real scope/hasSuggestions (tabChannels comes from the plain
        # lineupview.js the harness includes). Only the branches the click path never takes are
        # stubbed (renderView records instead of rendering; the rest are noops for names onClick
        # references only on other paths). Clicking Other tuners with the review filter on and the
        # only suggestion on the DVR tab: the tab stays clicked and the filter clears, rather than
        # normalizeFilters following the suggestion. Clicking back to DVR then keeps review, because
        # that tab does hold the suggestion.
        setup = """
const calls = [];
const renderView = () => calls.push([S.tab, S.filter]);
const selectRange = () => {}, chById = () => null, sidePanel = () => {};
const renderFrame = () => {}, frameFocusSig = () => null, busy = () => {}, saveFirst = () => {};
const postSaveFocusSig = (s) => s, showReview = () => {}, setCatalog = () => {}, clearFilters = () => {};
const autoNumberModal = () => {}, autoMatch = () => {}, acceptChecked = () => {}, checkHigh = () => {};
const downloadUnsaved = () => {}, discardPending = () => {}, guideModal = () => {}, editModal = () => {};
const lineupModal = () => {}, streamsModal = () => {}, bulkSet = () => {}, deleteSelected = () => {};
const useFirstPreview = () => {}, visibleChannels = () => [], providerName = () => "Prov";
const loadCatalog = () => {}, renderCatalogList = () => {}, selectAllCatalog = () => {}, addFromCatalog = () => {};
const toast = () => {}, toastError = () => {};
const PER_PAGE = 100;
const ch1 = { id: 1, name: "Raccoon", group: "", lineups: ["main"], streams: [{ provider: "p1", stream_id: "11" }] };
const view = { rows: [{ key: "main:coax-1", lineup: "main", channel: 1, number: "9", name: "Raccoon" }],
  not_sent: {}, others: [], lineups: [] };
let S = { tab: "dvr", filter: "review", view, channels: [ch1], lineup: "", group: "",
  pending: new Map([[1, { guide: { cands: [{ station_id: "9" }], checked: false }, backups: [] }]]) };
const ev = (tab) => ({ target: { matches: () => false,
  closest: (s) => (s === "[data-tab]" ? { dataset: { tab } } : null) } });
""" + grab("const hasSuggestions") + grab("scope") + grab("onClick")
        got = self.run_js_async(setup, """
await onClick(ev("others"));
const first = [S.tab, S.filter, [...calls]];
calls.length = 0;
S.filter = "review";
await onClick(ev("dvr"));
return [first, [S.tab, S.filter], calls];""")
        self.assertEqual(got, [["others", "all", [["others", "all"]]], ["dvr", "review"], [["dvr", "review"]]])

    def test_number_cell_shows_dvr_numbers_readonly(self):
        # Round 8: where Channels DVR ignores the playlist numbers, the row number is the DVR number,
        # read-only and labelled, with no data-num input to edit. A coax-numbered lineup keeps its input.
        setup = """
const esc = String;
let S = { view: { lineups: [{ id: "main", number_note: "DVR numbers" }] }, lineups: [] };
""" + grab("numberCellHtml")
        dvr_html, coax_html = self.run_js(setup, """
const c = { name: "X", number: "40" };
const e = { row: { lineup: "main", number: "500" } };
const dvrHtml = numberCellHtml(c, e);
S.view.lineups[0].number_note = "";
return [dvrHtml, numberCellHtml(c, e)];""")
        self.assertIn("readonly", dvr_html)
        self.assertIn('value="500"', dvr_html)
        self.assertIn("DVR numbers", dvr_html)
        self.assertIn("Numbered by Channels DVR, which ignores the playlist numbers", dvr_html)
        self.assertNotIn("data-num", dvr_html)
        self.assertIn("data-num", coax_html)
        # Round 16: the editable box shows the number the lineup sends (the row's), not the
        # channel's own stored number when the view row carries a different one.
        self.assertIn('value="500"', coax_html)
        self.assertNotIn("readonly", coax_html)

    def test_grid_row_carries_the_review_controls_under_its_name(self):
        # Round 8: in Grid the guide suggestion and the backup checks ride under the name cell, so
        # To review works there as in List; with nothing held, no review block renders. Real
        # gridEntryHtml/reviewControlsHtml/pendHtml/guideCell/nameCellHtml/numberCellHtml/
        # stationLabel/currentGuide (gridRowHtml and rowBadge come from the plain lineupview.js);
        # only the ui.js leaves (logo/icon/checkHtml/confidenceHtml) and small name helpers are
        # stubbed. The held guide carries idx as Auto-match stores it.
        setup = """
const esc = String;
const icon = () => "";
const logo = () => ""; const cached = (x) => x;
const checkHtml = (checked, attrs = "") => `<input type="checkbox" ${checked ? "checked" : ""} ${attrs}>`;
const confidenceHtml = () => "";
const providerName = (provs, id) => ({ p1: "Alpha TV" })[id] || id;
const pct = (v) => v;
const hasGuide = () => false;
const lineupCell = () => "";
const sourceOnly = () => "", sourceNote = () => "";
let S = { pending: new Map([[1, { guide: { checked: true, idx: 0, cands: [{ station_id: "9", call_sign: "KXXX", score: 0.9 }] },
    backups: [{ provider: "p1", stream_id: "21", name: "B", score: 80, checked: true }] }]]),
  view: { lineups: [{ id: "main", number_note: "", name: "Main" }], matches: {} },
  providers: [{ id: "p1", name: "Alpha TV" }], lineups: [], selected: new Set(), mode: "grid",
  filter: "review", tab: "dvr", sort: "manual", narrow: { matches: false },
  channels: [{ id: 1, name: "Raccoon Network HD", number: "5", streams: [{ provider: "p1", stream_id: "11", name: "A" }] }] };
""" + "\n".join([grab("const onProviders"), grab("const dragging"), grab("effectiveSort"), grab("const lineupName"),
                       grab("numberCellHtml"), grab("nameCellHtml"), grab("stationLabel"),
                       grab("guideCell"), grab("currentGuide"), grab("pendHtml"),
                       grab("reviewControlsHtml"), grab("gridEntryHtml")])
        with_review, without = self.run_js(setup, """
const entry = { key: "main:coax-1",
  channel: { id: 1, name: "Raccoon Network HD", number: "5", group: "", lineups: ["main"],
    streams: [{ provider: "p1", stream_id: "11", name: "A" }] },
  row: { key: "main:coax-1", lineup: "main", number: "5", name: "Raccoon Network HD", diff: [] }, reason: "" };
const held = gridEntryHtml(entry);
S.pending = new Map();
return [held, gridEntryHtml(entry)];""")
        self.assertIn("grid-review", with_review)
        self.assertIn("data-gcheck", with_review)
        self.assertIn("data-bcheck", with_review)
        self.assertIn("KXXX", with_review)
        self.assertNotIn("grid-review", without)

    def test_suggestion_check_syncs_the_twin_rows(self):
        # Round 9, sharpened Round 26: the same channel in two lineups has two rows; checking its
        # guide/backup suggestion in one ticks only that channel's twin box for that suggestion
        # (the $$ stub honors the selector's channel id and backup index, so a dropped scope in
        # onChange would tick other channels' boxes too and fail here).
        setup = """
const mkWrap = () => { const w = { on: undefined, classList: { toggle: (c, v) => { w.on = v; } } }; return w; };
const controls = [];
const ctl = (ch, kind, idx, checked) => { const wrap = mkWrap();
  const c = { ch, kind, idx, checked, wrap, dataset: kind === "g" ? {} : { bcheck: String(idx) },
              closest: (s) => (s === ".sugg" || s === ".bchip" ? wrap : null) };
  controls.push(c); return c; };
const g1 = [ctl(1, "g", null, false), ctl(1, "g", null, false)], g2 = ctl(2, "g", null, false);
const b10 = [ctl(1, "b", 0, true), ctl(1, "b", 0, true)], b11 = [ctl(1, "b", 1, true), ctl(1, "b", 1, true)];
const b20 = ctl(2, "b", 0, true);
const clickedG = mkWrap(), clickedB = mkWrap();
const $$ = (sel) => controls.filter((c) => {
  const mid = /\\[data-id="(\\d+)"\\]/.exec(sel), mb = /\\[data-bcheck="(\\d+)"\\]/.exec(sel);
  if (mid && c.ch !== Number(mid[1])) return false;
  if (mb) return c.kind === "b" && c.idx === Number(mb[1]);
  if (sel.includes("[data-gcheck]")) return c.kind === "g";
  return false; });
const root = {};
const refreshPendingBar = () => {};
let S = { pending: new Map([
  [1, { guide: { checked: false }, backups: [{ checked: true }, { checked: true }] }],
  [2, { backups: [{ checked: true }] }]]) };
""" + grab("onChange")
        got = self.run_js_async(setup, """
const rowOf = (id) => ({ dataset: { id: String(id) } });
const bTarget = { matches: (s) => s === "[data-bcheck]", checked: false, dataset: { bcheck: "0" },
  closest: (s) => (s === "tr[data-id]" ? rowOf(1) : s === ".bchip" ? clickedB : null) };
await onChange({ target: bTarget });
const gTarget = { matches: (s) => s === "[data-gcheck]", checked: true, dataset: {},
  closest: (s) => (s === "tr[data-id]" ? rowOf(1) : s === ".sugg" ? clickedG : null) };
await onChange({ target: gTarget });
const p1 = S.pending.get(1), p2 = S.pending.get(2);
return [p1.backups[0].checked, b10.map((t) => t.checked), b10.map((t) => t.wrap.on),
        b11.map((t) => t.checked), b20.checked, clickedB.on,
        p1.guide.checked, g1.map((t) => t.checked), g2.checked, p2.backups[0].checked];""")
        self.assertEqual(got, [False, [False, False], [False, False], [True, True], True, False,
                               True, [True, True], False, True])

    def _use_first_apply_run(self, reject):
        # useFirstPreview with a deferred streamOrders save and a querySelector that answers
        # "[data-uf]:checked" from the stub checkbox, like the real modal. Round 10: the busy stub
        # now mimics the real ui.js busy (disable the button, re-enable it in a finally), so only
        # the preview's own .finally(() => syncApply()) -- which runs after busy settles -- can
        # leave Apply disabled when nothing is checked any more; the old pass-through stub let the
        # error branch's syncApply be the last word and hid that ordering.
        ch = channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11"))
        setup = """
const calls = [];
const handlers = {};
const applyBtn = { disabled: false, onclick: null };
const check = { checked: true };
const toEl = { textContent: "" };
const el = { addEventListener(n, f) { handlers[n] = f; },
             querySelector: (s) => (s === "[data-uf]:checked" ? (check.checked ? check : null)
               : s === '[data-uf="0"]' ? check : toEl) };
let settleOrders;
const gate = new Promise((resolve, reject) => { settleOrders = { resolve, reject }; });
const storedStreams = [{provider: "p2", stream_id: "21", name: "Stream 21"}, {provider: "p1", stream_id: "11", name: "Stream 11"}];
const api = { getChannel: async (id) => ({ id, streams: JSON.parse(JSON.stringify(storedStreams)) }),
              streamOrders: async (items) => { calls.push(["streamOrders", items]); return gate; } };
// Round 10: mimic the real busy (ui.js) -- disable, then re-enable in a finally; see the helper note.
const busy = async (btn, fn) => { btn.disabled = true; try { return await fn(); } finally { btn.disabled = false; } };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const providerName = (provs, id) => ({ p1: "Alpha TV", p2: "Beta IPTV" })[id] || id;
const checkHtml = () => "";
const icon = () => "";
const esc = String;
const openModal = () => ({ el, close() { calls.push(["close"]); } });
const $ = () => applyBtn;
const reload = async () => { calls.push(["reload"]); return true; };
const autoMatch = () => {};
let S = { view: { matches: {} }, providers: [], channels: [] };
""" + grab("useFirstPreview")
        uf_change = ('handlers.change({ target: { matches: (s) => s === "[data-uf]", closest: () => null } });')
        if reject:
            body = """
useFirstPreview("p1", %s);
const seen = [];
const done = applyBtn.onclick({ currentTarget: applyBtn });
await new Promise((r) => setTimeout(r, 10));
seen.push(applyBtn.disabled);
check.checked = false;
%s
seen.push(applyBtn.disabled);
settleOrders.reject(new Error("boom"));
await done;
seen.push(applyBtn.disabled);
check.checked = true;
%s
seen.push(applyBtn.disabled);
return [seen, calls.map((c) => c[0])];""" % (json.dumps([ch]), uf_change, uf_change)
        else:
            body = """
useFirstPreview("p1", %s);
const seen = [];
const done = applyBtn.onclick({ currentTarget: applyBtn });
await new Promise((r) => setTimeout(r, 10));
seen.push(applyBtn.disabled);
check.checked = true;
%s
seen.push(applyBtn.disabled);
settleOrders.resolve({ updated: [1], stale: [] });
await done;
return [seen, calls.map((c) => c[0])];""" % (json.dumps([ch]), uf_change)
        return self.run_js_async(setup, body)

    def test_use_first_apply_stays_disabled_while_the_save_is_in_flight(self):
        # Round 9: from the click until the save settles, Apply stays disabled even when a
        # checkbox change re-runs syncApply; success then closes and reloads as before.
        seen, order = self._use_first_apply_run(reject=False)
        self.assertEqual(seen, [True, True])
        self.assertEqual(order, ["streamOrders", "close", "toast", "reload"])

    def test_use_first_apply_reenables_after_a_failed_save_only_when_still_checked(self):
        # Round 9/10: on error the applying flag clears and syncApply re-enables Apply only when
        # a change is still checked (it is not, after the uncheck above, until it is re-checked).
        # Round 10 pins the ordering too: the stubbed busy re-enables the button in its finally,
        # and the preview's own .finally(syncApply) runs after it, so after `await done` the
        # unchecked Apply is disabled again (seen[2]) -- with the old code it ended enabled.
        seen, order = self._use_first_apply_run(reject=True)
        self.assertEqual(seen, [True, True, True, False])
        self.assertEqual(order, ["streamOrders", "toastError"])

    def test_restore_frame_focus_falls_back_to_the_catalog_search(self):
        # Round 9: focus was in the catalog panel and its control is gone (Retry mid-reload):
        # restore lands on #catQ instead of dropping focus; elsewhere a missing target is false.
        setup = """
const log = [];
const catQ = { focus: (o) => log.push("q", o) };
const root = { querySelector: (s) => (s === "#catQ" ? catQ : null) };
""" + grab("restoreFrameFocus")
        got = self.run_js(setup, """
const a = restoreFrameFocus({ sel: '.cat-panel [data-act="cat-retry"]', typed: false });
const b = restoreFrameFocus({ sel: '[data-tab="dvr"]', typed: false });
return [a, b, log];""")
        self.assertEqual(got, [True, False, ["q", {"preventScroll": True}]])

    def test_load_view_schedules_two_rechecks_then_stops(self):
        # Round 10 (was Round 9's one recheck): loadView(depth) arms a 6 s timer while depth < 2,
        # each firing clearing the prior timer and calling loadView(depth + 1) -- so a plain call
        # reads three times in all (itself plus two rechecks). Round 14: every read also clears
        # any pending timer on entry, and the last recheck arms the 300 s follow instead of
        # nothing (loadView(2) directly arms that follow too). Timers are captured by hand
        # (globalThis override); the real ones come back only for the 10 ms ticks that let a fired read land.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let viewCalls = 0, renders = 0;
const api = { lineupView: async () => { viewCalls++; return { lineups: [], rows: [] }; } };
const renderView = () => { renders++; };
const toastError = () => {};
let S = { sort: "manual", view: null };
const realSetTimeout = globalThis.setTimeout, realClearTimeout = globalThis.clearTimeout;
const timers = [], clears = [];
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
const stubTimers = () => {
  globalThis.setTimeout = (fn, ms) => { timers.push([fn, ms]); return 4242; };
  globalThis.clearTimeout = (id) => { clears.push(id); };
};
const realTimers = () => { globalThis.setTimeout = realSetTimeout; globalThis.clearTimeout = realClearTimeout; };
const tick = () => new Promise((r) => realSetTimeout(r, 10));
stubTimers();
await loadView();
const first = [viewCalls, timers.length, timers[0] && timers[0][1], clears.length, renders];
const recheck1 = timers[0][0];
recheck1();
await tick();   // Round 13: the recheck arms its own timer only once its read settles
const afterFirst = [viewCalls, timers.length, timers[1] && timers[1][1], clears.length];
const recheck2 = timers[1][0];
realTimers();
await tick();
const second = [viewCalls, renders];
timers.length = 0;
stubTimers();
recheck2();
await tick();   // depth 2 settles under the captured timers and arms the slow follow
const afterSecond = [viewCalls, timers.length, timers[0] && timers[0][1], clears.length];
realTimers();
const third = [viewCalls, renders];
stubTimers();
await loadView(2);
const direct = [timers.length, timers[0] && timers[0][1], viewCalls, renders];
realTimers();
return [first, afterFirst, second, afterSecond, third, direct];""")
        self.assertEqual(got, [[1, 1, 6000, 2, 1], [2, 2, 6000, 4], [2, 2],
                               [3, 1, 300000, 6], [3, 3], [2, 300000, 4, 4]])

    def test_load_view_failed_recheck_keeps_the_last_good_view_quietly(self):
        # RevEngine round 11 #2: a background recheck (depth > 0) that fails keeps the last good
        # view object, with no toastError and no renderView. The depth-0 contract is unchanged: a
        # failing plain read toasts once ("Could not read the lineup") and clears S.view to null.
        # Timer stubbing as in test_load_view_schedules_two_rechecks_then_stops above.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let mode = "ok", renders = 0;
const toasts = [];
const V = { lineups: [], rows: [{ key: "v" }] };
const api = { lineupView: async () => { if (mode === "fail") throw new Error("boom"); return V; } };
const renderView = () => { renders++; };
const toastError = (what, err) => toasts.push([what, err && err.message]);
let S = { sort: "manual", view: null };
const realSetTimeout = globalThis.setTimeout, realClearTimeout = globalThis.clearTimeout;
const timers = [], clears = [];
""" + grab("loadView")
        got = self.run_js_async(setup, """
const stubTimers = () => {
  globalThis.setTimeout = (fn, ms) => { timers.push([fn, ms]); return 4242; };
  globalThis.clearTimeout = (id) => { clears.push(id); };
};
const realTimers = () => { globalThis.setTimeout = realSetTimeout; globalThis.clearTimeout = realClearTimeout; };
stubTimers();
await loadView();
const first = [S.view === V, renders];
mode = "fail";
toasts.length = 0; renders = 0; timers.length = 0; clears.length = 0;
await loadView(1);
const recheck = [S.view === V, toasts.length, renders];
realTimers();
toasts.length = 0; renders = 0; timers.length = 0; clears.length = 0;
stubTimers();
await loadView();
const depth0 = [S.view, toasts.slice(), renders];
realTimers();
return [first, recheck, depth0];""")
        self.assertEqual(got, [[True, 1], [True, 0, 0],
                               [None, [["Could not read the lineup", "boom"]], 1]])

    def test_side_panel_double_click_while_opening_reads_the_channel_once(self):
        # Round 11 A, updated Round 15: sidePanel takes a per-request token synchronously; a second
        # call while the first read is pending supersedes it (two getChannels, still one modal --
        # only the latest read owns the token and opens); the wrapped m.close releases the token,
        # so a later call reads and opens again.
        stored = [{"provider": "p1", "stream_id": "11", "name": "A"},
                  {"provider": "p2", "stream_id": "21", "name": "B"}]
        got = self.run_js_async(self.panel_setup(stored, 'return { id: 1, streams: body.streams };'), """
let resolveGate;
gate = { promise: new Promise((r) => { resolveGate = r; }) };
const p1 = sidePanel(ch0);
const p2 = sidePanel(ch0);
const during = [getCalls, modalCalls];
resolveGate({ id: 1, name: "Raccoon", streams: [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p2", stream_id: "21", name: "B" }] });
await p1; await p2;
const opened = [getCalls, modalCalls, S._panelToken];
lastModal.close();   // the wrapped close captured from openModal's return
const afterClose = [S._panelToken, origCloseCalls];
await sidePanel(ch0);
return [during, opened, afterClose, [getCalls, modalCalls, S._panelToken]];""")
        self.assertEqual(got, [[2, 0], [2, 1, 2], [None, 1], [3, 2, 3]])

    def test_add_backup_dialog_waiting_on_the_queue_does_not_open_over_a_newer_panel(self):
        # Round 27: Add backup closes panel A and waits for its save queue. Opening panel B in
        # that wait reserves a newer panel sequence, so when A's queue settles A's editor must
        # not open over B (A's save itself still lands).
        stored = [{"provider": "p1", "stream_id": "11", "name": "A"},
                  {"provider": "p2", "stream_id": "21", "name": "B"}]
        got = self.run_js_async(
            self.panel_setup(stored, 'await updGate; stored = body.streams.map((s) => ({ ...s })); '
                                     'return { id: 1, streams: body.streams };'), """
await sidePanel(ch0);
const modalA = lastModal;
let releaseUpdate;
updGate = new Promise((r) => { releaseUpdate = r; });
opFn({ type: "disable", key: "p1:11", occ: 0, wasDisabled: false, baseCount: 1, disabled: true });
const tick = () => new Promise((r) => setTimeout(r, 10));
await tick(); await tick();
const clickP = modalA.handlers.click({ target: { closest: (s) => (s === "[data-side]"
  ? { dataset: { side: "streams" } } : null) } });   // Round 29: Add backup itself, not Edit
await tick();
const pB = sidePanel(ch0);
await tick();
releaseUpdate();
await clickP; await pB;
return [modalCalls, calls];""")
        self.assertEqual(got, [2, [["update", {
            "streams": [{"provider": "p1", "stream_id": "11", "disabled": True},
                        {"provider": "p2", "stream_id": "21"}],
            "was_streams": [{"provider": "p1", "stream_id": "11"},
                            {"provider": "p2", "stream_id": "21"}]}]]])

    def test_add_backup_opens_the_streams_editor_when_no_newer_panel_takes_over(self):
        # Round 28 (control for the newer-panel race above): with no second panel, the queued
        # save settles and the streams editor opens once, after the save.
        stored = [{"provider": "p1", "stream_id": "11", "name": "A"},
                  {"provider": "p2", "stream_id": "21", "name": "B"}]
        got = self.run_js_async(
            self.panel_setup(stored, 'await updGate; stored = body.streams.map((s) => ({ ...s })); '
                                     'return { id: 1, streams: body.streams };'), """
await sidePanel(ch0);
const modalA = lastModal;
let releaseUpdate;
updGate = new Promise((r) => { releaseUpdate = r; });
opFn({ type: "disable", key: "p1:11", occ: 0, wasDisabled: false, baseCount: 1, disabled: true });
const tick = () => new Promise((r) => setTimeout(r, 10));
await tick(); await tick();
const clickP = modalA.handlers.click({ target: { closest: (s) => (s === "[data-side]"
  ? { dataset: { side: "streams" } } : null) } });
await tick();
releaseUpdate();
await clickP;
return [modalCalls, calls];""")
        self.assertEqual(got, [1, [["update", {
            "streams": [{"provider": "p1", "stream_id": "11", "disabled": True},
                        {"provider": "p2", "stream_id": "21"}],
            "was_streams": [{"provider": "p1", "stream_id": "11"},
                            {"provider": "p2", "stream_id": "21"}]}],
            ["streamsModal", 1]]])

    def test_side_panel_read_does_not_revert_a_toggle_confirmed_while_it_was_in_flight(self):
        # Round 28: the panel's fresh read merges only streams: a channel switched off and
        # confirmed while the delayed read was in flight stays off in the page record.
        stored = [{"provider": "p1", "stream_id": "11", "name": "A"}]
        got = self.run_js_async(self.panel_setup(stored, 'return { id: 1, streams: body.streams };'), """
let resolveGate;
gate = { promise: new Promise((r) => { resolveGate = r; }) };
const p = sidePanel(ch0);
ch0.enabled = false;   // the row toggle confirms meanwhile
resolveGate({ id: 1, name: "Raccoon", enabled: true,
              streams: [{ provider: "p1", stream_id: "11", name: "A" }] });
await p;
return [ch0.enabled, modalCalls];""")
        self.assertEqual(got, [False, 1])

    def test_side_panel_read_does_not_revert_a_toggle_pair_confirmed_while_in_flight(self):
        # Round 47: off confirmed then on confirmed during the read (the value is back at its
        # start value, which the old compare could not tell from no toggle): the stale fetched
        # Off must not overwrite the confirmed On. The sequence map stands in for the two
        # setChannelEnabled confirmations that landed meanwhile.
        stored = [{"provider": "p1", "stream_id": "11", "name": "A"}]
        got = self.run_js_async(self.panel_setup(stored, 'return { id: 1, streams: body.streams };'), """
let resolveGate;
gate = { promise: new Promise((r) => { resolveGate = r; }) };
const p = sidePanel(ch0);
S._enabledSeq = new Map([[1, 2]]);   // off confirmed, then on confirmed, while the read flew
resolveGate({ id: 1, name: "Raccoon", enabled: false,
              streams: [{ provider: "p1", "stream_id": "11", name: "A" }] });
await p;
return ch0.enabled !== false;""")
        self.assertTrue(got)

    def test_failed_panel_save_recovery_skips_rebuild_when_an_edit_was_queued_during_the_read(self):
        # Round 29: the recovery read settles after a newer edit was queued: it must not rebuild
        # the draft under that edit (the queued edit reconciles when it lands).
        stored = [{"provider": "p1", "stream_id": "11", "name": "A"},
                  {"provider": "p2", "stream_id": "21", "name": "B"}]
        got = self.run_js_async(
            self.panel_setup(stored, 'if (body.streams.some((s) => s.disabled)) throw new Error("save boom"); '
                                     'await updGate; stored = body.streams.map((s) => ({ ...s })); '
                                     'return { id: 1, streams: body.streams };'), """
await sidePanel(ch0);
let resolveFirst, resolveRecovery, releaseUpdate;
updGate = new Promise((r) => { releaseUpdate = r; });
gate = { promise: new Promise((r) => { resolveFirst = r; }) };
opFn({ type: "disable", key: "p1:11", occ: 0, wasDisabled: false, baseCount: 1, disabled: true });
resolveFirst({ id: 1, streams: JSON.parse(JSON.stringify(stored)) });
gate = { promise: new Promise((r) => { resolveRecovery = r; }) };
const tick = () => new Promise((r) => setTimeout(r, 10));
await tick(); await tick();   // the disable failed; the recovery read is in flight
opFn({ type: "first", key: "p2:21", occ: 0, wasDisabled: false, baseCount: 1, baseSig: "p1:11,p2:21" });
resolveRecovery({ id: 1, streams: [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p2", stream_id: "21", name: "B" },
  { provider: "p2", stream_id: "31", name: "C" }] });
await tick(); await tick();
const mid = draftStreams.map((s) => s.stream_id);
releaseUpdate();
await tick(); await tick(); await tick();
return [mid, draftStreams.map((s) => s.stream_id), stored.map((s) => s.stream_id)];""")
        self.assertEqual(got, [["11", "21"], ["21", "11", "31"], ["21", "11", "31"]])

    def test_side_panel_switch_starts_from_the_fetched_enabled_state(self):
        # Round 37: with no local toggle during the read, the panel switch adopts the fetched
        # enabled state (the table record is stale here: another browser turned it off).
        stored = [{"provider": "p1", "stream_id": "11", "name": "A"}]
        got = self.run_js_async(self.panel_setup(stored, 'return { id: 1, streams: body.streams };'), """
let resolveGate;
gate = { promise: new Promise((r) => { resolveGate = r; }) };
const p = sidePanel(ch0);
resolveGate({ id: 1, name: "Raccoon", enabled: false,
              streams: [{ provider: "p1", stream_id: "11", name: "A" }] });
await p;
return [ch0.enabled, modalCalls];""")
        self.assertEqual(got, [False, 1])

    def test_enabled_save_mirrors_the_switch_on_both_twin_rows(self):
        # Round 11 B: saving data-enabled syncs every tr[data-id] row for the channel: both [data-enabled]
        # boxes take the saved state and both rows toggle the disabled class, not only the clicked row's.
        setup = """
const calls = [];
const ch = { id: 1, enabled: true, streams: [] };
const chById = (id) => ch;
let S = { channels: [ch] };
const rowToggles = [[], []];
const rows = rowToggles.map((rec) => ({ dataset: { id: "1" }, classList: { toggle: (c, v) => rec.push([c, v]) } }));
const enEls = [{ checked: true }, { checked: true }];
const $$ = (sel) => (sel.includes("[data-enabled]") ? enEls : rows);
const root = {};
const $ = () => null;
const enabledToggles = new Map();
const api = { updateChannel: async (id, body) => { calls.push([id, body]); return { enabled: false }; } };
const renderFrame = () => {}, loadView = () => {};
const toastError = (...a) => calls.push(["toastError", ...a]);
""" + grab("setChannelEnabled") + grab("syncEnabled") + grab("onChange")
        got = self.run_js_async(setup, """
const t = { matches: (s) => s === "[data-enabled]", checked: false, closest: (s) => rows[0] };
await onChange({ target: t });
return [ch.enabled, enEls.map((e) => e.checked), rowToggles, calls];""")
        self.assertEqual(got[0], False)
        self.assertEqual(got[1], [False, False])
        self.assertEqual(got[2][1], [["disabled", True]])                 # the twin row toggled too
        self.assertEqual(got[2][0][-1], ["disabled", True])               # and the clicked row ends disabled
        self.assertEqual(got[3], [[1, {"enabled": False}]])

    def test_a_failed_view_read_keeps_the_chosen_dvr_sort_until_the_next_read(self):
        # Round 11 C: loadView no longer rewrites S.sort when the read fails; effectiveSort() falls back
        # to manual only while there is no view, and a later successful read restores dvr. An explicit
        # manual choice is untouched by a successful read. (Timer capture as in the round-10 loadView
        # test; renderView is a noop stub here.)
        setup = """
let viewSeq = 0;
let viewTimer = null;
let mode = "fail", renders = 0;
const toasts = [];
const api = { lineupView: async () => { if (mode === "fail") throw new Error("boom"); return { checked: true, rows: [] }; } };
const renderView = () => { renders++; };
const toastError = (what, err) => toasts.push([what, err && err.message]);
let S = { sort: "dvr", view: { rows: [{ key: "old" }] } };
const realSetTimeout = globalThis.setTimeout, realClearTimeout = globalThis.clearTimeout;
const timers = [];
""" + grab("loadView") + grab("effectiveSort")
        got = self.run_js_async(setup, """
globalThis.setTimeout = (fn, ms) => { timers.push([fn, ms]); return 4242; };
globalThis.clearTimeout = () => {};
await loadView();
const afterFail = [S.sort, effectiveSort(), S.view, timers.length];
mode = "ok";
await loadView();
const afterOk = [S.sort, effectiveSort(), S.view && S.view.rows.length];
S.sort = "manual";
await loadView();
const afterManual = [S.sort, effectiveSort()];
globalThis.setTimeout = realSetTimeout; globalThis.clearTimeout = realClearTimeout;
return [afterFail, afterOk, afterManual, renders, toasts];""")
        self.assertEqual(got[0], ["dvr", "manual", None, 1])
        self.assertEqual(got[1], ["dvr", "dvr", 0])
        self.assertEqual(got[2], ["manual", "manual"])
        self.assertEqual(got[3], 3)
        self.assertEqual(got[4], [["Could not read the lineup", "boom"]])

    def test_order_list_cancel_after_a_rebind_restores_the_refreshed_list(self):
        # Round 11 D: a rebuild mid-drag rebinds to the fresh copy and resets drag.orig to the refreshed
        # list ([A, B, C] with C added elsewhere), so a later pointercancel restores that refreshed order,
        # not the pre-drag [A, B]. Without a rebuild, pointercancel still restores the pre-drag order
        # (test_order_list_pointercancel_restores_the_pre_drag_order_and_emits_no_op above).
        setup = self.ORDERLIST_DOM + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const onOp = (op) => ops.push(op);
const streams = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p1", stream_id: "12", name: "B" },
];
const draw = orderList(el, streams, { onOp });
let threw = false, mid = null;
try {
  listHandlers.pointerdown({ target: { closest: (s) => (s === ".backup-item" ? { dataset: { i: "1" } } : null) },
    button: 0, clientY: 30, pointerId: 1 });
  listHandlers.pointermove({ pointerId: 1, clientY: 55, preventDefault() {} });
  streams.splice(0, streams.length,
    { provider: "p1", stream_id: "11", name: "A" }, { provider: "p1", stream_id: "12", name: "B" },
    { provider: "p1", stream_id: "13", name: "C" });
  draw();
  listHandlers.pointermove({ pointerId: 1, clientY: 5, preventDefault() {} });
  mid = streams.map((s) => s.name);
  listHandlers.pointercancel({ pointerId: 1 });
  listHandlers.pointerup({ pointerId: 1 });
} catch (e) { threw = true; }
return [threw, mid, streams.map((s) => s.provider + ":" + s.stream_id), ops];""")
        self.assertEqual(got, [False, ["B", "A", "C"], ["p1:11", "p1:12", "p1:13"], []])

    def test_auto_number_shown_scope_is_captured_at_open_and_refreshed_by_the_lineup_picker(self):
        # Round 11 E: with no selection, capturedIds is pickIds() at open for the shown scope too: a view
        # arriving meanwhile (visibleChannels now returns only A) does not shrink the renumber, and its
        # count still says the scope that was shown. Picking another lineup in the dialog recaptures that
        # lineup's scope (only when !sel; the selection scope is pinned by the round-10 test above).
        chans = [{"id": 1, "number": "", "lineups": ["main"]},
                 {"id": 2, "number": "", "lineups": ["main", "kids"]},
                 {"id": 3, "number": "", "lineups": ["kids"]}]
        setup = """
const calls = [];
const channels = %s;
let visible = [channels[0], channels[1]];
const okBtn = { onclick: null };
const stubs = { "#anLineup": { value: "", onchange: null }, "#anShared": { textContent: "" },
  "#anStart": { value: "10" }, "#anStep": { value: "1" }, "#anOnly": { checked: false }, "[data-ok]": okBtn };
const $ = (sel) => stubs[sel];
const openModal = () => ({ el: { addEventListener() {} }, close() { this.closed = true; } });
const switchHtml = () => "";
const icon = () => "";
const esc = String;
const busy = async (b, fn) => { await fn(); };
const shownUnder = () => "";
const sorter = () => () => 0;
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const api = { autonumber: async (b) => { calls.push(["autonumber", b]); return { numbers: {} }; } };
const visibleChannels = () => visible;
const lineupsOf = (c) => c.lineups || [];
const chById = (id) => channels.find((c) => c.id === id);
const renderRows = () => {}, loadView = () => {};
let S = { selected: new Set(), view: null, lineup: "", filter: "all", q: "",
  lineups: [{ id: "main", channels: [1, 2] }, { id: "kids", channels: [2, 3] }],
  channels, offLineups: new Set(), pending: new Map() };
""" % json.dumps(chans) + grab("positionalLineups") + grab("autoNumberNear") + grab("autoNumberModal")
        shown = self.run_js_async(setup, """
autoNumberModal();
const sharedAtOpen = stubs["#anShared"].textContent;
visible = [channels[0]];
await okBtn.onclick({ currentTarget: okBtn });
return [sharedAtOpen, calls];""")
        self.assertEqual(shown[0], "2 channels.")
        self.assertEqual([c for c in shown[1] if c[0] == "autonumber"],
                         [["autonumber", {"start": 10, "step": 1, "ids": [1, 2], "only_enabled": False}]])
        picked = self.run_js_async(setup, """
autoNumberModal();
stubs["#anLineup"].value = "kids";
stubs["#anLineup"].onchange();
const sharedAfterPick = stubs["#anShared"].textContent;
await okBtn.onclick({ currentTarget: okBtn });
return [sharedAfterPick, calls];""")
        self.assertTrue(picked[0].startswith("2 channels."))
        self.assertEqual([c for c in picked[1] if c[0] == "autonumber"],
                         [["autonumber", {"start": 10, "step": 1, "ids": [2, 3], "only_enabled": False}]])

    def test_render_view_rebuilds_the_frame_when_the_other_tuners_tab_changes(self):
        # Round 11 F: renderView's gridSig carries an others segment, so entering or leaving Other tuners
        # rebuilds the frame even in List mode (gridOn false throughout); staying put does not.
        # Behavioral grab: real renderView/othersTab, gridOn/onProviders and the frame leaves stubbed.
        setup = """
let frames = 0;
const renderFrame = () => { frames++; };
const gridOn = () => false;
const onProviders = () => [{ id: "p1" }];
const normalizeFilters = () => {}, captureFrameFocus = () => null, restoreFrameFocus = () => {};
const viewHeadHtml = () => "", sortOpts = () => "", countersHtml = () => "", counters = () => ({});
const syncSelectionBar = () => {}, renderRows = () => {};
const $ = () => null;
const $$ = () => [];
const root = {};
let S = { tab: "dvr", view: {}, frameGrid: "false||p1", filter: "all" };
""" + grab("othersTab") + grab("frameSignature") + grab("renderView")
        got = self.run_js(setup, """
renderView();
const onDvr = [frames, S.frameGrid];
S.tab = "others";
renderView();
const onOthers = [frames, S.frameGrid];
renderView();
const stillOthers = frames;
S.tab = "dvr";
renderView();
return [onDvr, onOthers, stillOthers, frames, S.frameGrid];""")
        self.assertEqual(got, [[0, "false||p1"], [1, "false|others|p1"], 1, 2, "false||p1"])
        self.assertIn('othersTab() ? "others" : ""', grab("frameSignature"))

    def test_side_panel_refusals_toast_even_after_the_page_was_left(self):
        # Round 11 G: refuse() (and the keep-one / all-disabled branches) toast unconditionally — the
        # toast is global — while rebuild/draw still wait for the panel to own the page. Each op is
        # queued behind a deferred re-read; S is flipped away (null, as in REV7) before it resolves.
        update = 'return { id: 1, streams: body.streams };'
        # (i) The targeted stream is gone from the stored list: idx < 0 refuses.
        gone = self.run_js_async(self.panel_setup(
            [{"provider": "p1", "stream_id": "11", "name": "A"}, {"provider": "p2", "stream_id": "21", "name": "B"}],
            update), """
await sidePanel(ch0);
let resolveGate;
gate = { promise: new Promise((r) => { resolveGate = r; }) };
opFn({ type: "remove", key: "p1:11", occ: 0, wasDisabled: false });
S = {};   // a new page state, not null: only the identity check rejects this completion (Round 20)
resolveGate({ id: 1, name: "Raccoon", streams: [{ provider: "p2", stream_id: "21", name: "B" }] });
await new Promise((r) => setTimeout(r, 20));
return [calls, drawCalls, draftStreams.map((s) => s.provider + ":" + s.stream_id), settleCalls];""")
        self.assertEqual(gone, [[["toast", "Streams changed elsewhere",
                                  "That stream is no longer on this channel; showing the latest.", "warn"]],
                                0, ["p1:11", "p2:21"], 0])
        # (ii) Disabling the only stream would leave none enabled: the KEEP_ONE toast still fires.
        all_off = self.run_js_async(self.panel_setup(
            [{"provider": "p1", "stream_id": "11", "name": "A"}], update), """
await sidePanel(ch0);
let resolveGate;
gate = { promise: new Promise((r) => { resolveGate = r; }) };
opFn({ type: "disable", key: "p1:11", occ: 0, wasDisabled: false, disabled: true });
S = {};   // a new page state, not null: only the identity check rejects this completion (Round 20)
resolveGate({ id: 1, name: "Raccoon", streams: [{ provider: "p1", stream_id: "11", name: "A" }] });
await new Promise((r) => setTimeout(r, 20));
return [calls, drawCalls, draftStreams.map((s) => s.provider + ":" + s.stream_id)];""")
        self.assertEqual(all_off, [[["toast", "Keep one stream enabled",
                                     "A channel needs at least one stream that is not disabled.", "warn"]],
                                   0, ["p1:11"]])
        # (iii) Removing the only stream: the keep-one-stream toast fires off-page too.
        keep_one = self.run_js_async(self.panel_setup(
            [{"provider": "p1", "stream_id": "11", "name": "A"}], update), """
await sidePanel(ch0);
let resolveGate;
gate = { promise: new Promise((r) => { resolveGate = r; }) };
opFn({ type: "remove", key: "p1:11", occ: 0, wasDisabled: false });
S = {};   // a new page state, not null: only the identity check rejects this completion (Round 20)
resolveGate({ id: 1, name: "Raccoon", streams: [{ provider: "p1", stream_id: "11", name: "A" }] });
await new Promise((r) => setTimeout(r, 20));
return [calls, drawCalls];""")
        self.assertEqual(keep_one, [[["toast", "Keep one stream",
                                      "A channel needs at least one stream; add one before removing this one.", "warn"]],
                                    0])

    def test_side_panel_first_op_refuses_a_stream_no_longer_listed(self):
        # Round 11 H(ii): a "first" op on a stream the provider no longer lists (missing) refuses with
        # its own toast and a rebuild, sending no update (the provider_off twin is the round-10 test).
        a = {"provider": "p1", "stream_id": "11", "name": "A"}
        gone = {"provider": "p2", "stream_id": "21", "name": "B", "missing": True}
        got = self.run_js_async(self.panel_setup([a, gone], 'return { id: 1, streams: body.streams };'), """
await sidePanel(ch0);
opFn({ type: "first", key: "p2:21", occ: 0, wasDisabled: false, baseCount: 1,
       baseSig: "p1:11,p2:21" });
await new Promise((r) => setTimeout(r, 10));
return [calls, drawCalls];""")
        self.assertEqual(got, [[["toast", "Stream no longer listed",
                                 "That stream is no longer in its provider's list and will not play first; showing the latest.",
                                 "warn"]], 1])

    def test_side_panel_copy_says_removing_the_playing_stream_moves_playback(self):
        src = read("pages", "channels.js")
        self.assertIn("disabling or removing the stream that is playing moves playback", src)
        self.assertIn("Reordering never switches a stream that is playing", src)

    def test_frame_signature_is_shared_by_both_renders(self):
        # Round 12: renderView and renderFrameInner build one frame signature, so a tab or provider
        # change counts the same way in both and the frame still refocuses.
        setup = """
const gridOn = () => true;
const othersTab = () => S.tab === "others";
const onProviders = () => [{id: "p1"}, {id: "p2"}];
let S = {tab: "dvr"};
""" + grab("frameSignature")
        got = self.run_js(setup, """
const dvr = frameSignature();
S.tab = "others";
return [dvr, frameSignature()];""")
        self.assertEqual(got, ["true||p1,p2", "true|others|p1,p2"])
        self.assertGreaterEqual(read("pages", "channels.js").count("frameSignature()"), 3)

    def test_restore_frame_focus_falls_back_to_the_visible_select_all_twin(self):
        # Round 12: a captured control hidden in the new frame (no client rects) refocuses its visible
        # twin under the other scope prefix instead of focusing a hidden box; both hidden refocuses none.
        setup = """
const hiddenEl = {focused: false, value: "", getClientRects: () => [], focus() { this.focused = true; }};
const shownEl = {focused: false, value: "", getClientRects: () => [{}], focus() { this.focused = true; }};
const els = {'.table-wrap [data-check-all=""]': hiddenEl, '.phone-select-all [data-check-all=""]': shownEl};
const root = {querySelector: (s) => els[s] || null};
""" + grab("restoreFrameFocus")
        got = self.run_js(setup, """
const sig = {sel: '.table-wrap [data-check-all=""]', value: "", typed: false, start: null, end: null};
const a = restoreFrameFocus(sig);
const seenA = [a, shownEl.focused, hiddenEl.focused];
hiddenEl.focused = false; shownEl.focused = false;
hiddenEl.getClientRects = () => [{}];
const b = restoreFrameFocus(sig);
const seenB = [b, hiddenEl.focused, shownEl.focused];
hiddenEl.focused = false; shownEl.focused = false;
hiddenEl.getClientRects = () => [];
shownEl.getClientRects = () => [];   // both twins hidden now: nothing to refocus
const c = restoreFrameFocus(sig);
return [...seenA, ...seenB, c, hiddenEl.focused, shownEl.focused];""")
        self.assertEqual(got, [True, True, False, True, True, False, False, False, False])

    def test_set_channel_enabled_serializes_toggles_for_one_channel(self):
        # Round 12: a toggle issued while one is in flight records the latest want and shares the work;
        # the first answer lands, the changed want is sent again, and the last answer ends stored.
        setup = """
let S = {channels: [{id: 1, enabled: true}]};
const chById = (id) => S.channels.find((c) => c.id === id);
const enabledToggles = new Map();
const calls = [];
const resolvers = [];
const api = {updateChannel: (id, body) => { calls.push(body.enabled); return new Promise((res, rej) => resolvers.push({res, rej})); }};
""" + grab("setChannelEnabled")
        got = self.run_js_async(setup, """
const tick = () => new Promise((r) => setTimeout(r, 0));
const p1 = setChannelEnabled(1, false);
const p2 = setChannelEnabled(1, true);
await tick();
const during = [...calls];
resolvers[0].res({enabled: false});
await tick(); await tick();
const afterFirst = [...calls];
resolvers[1].res({enabled: true});
await Promise.all([p1, p2]);
return [during, afterFirst, calls, S.channels[0].enabled];""")
        self.assertEqual(got, [[False], [False, True], [False, True], True])

    def test_set_channel_enabled_rejects_and_clears_the_in_flight_entry(self):
        # Round 12: an api failure rejects with the channel unchanged and clears the in-flight entry,
        # so the next toggle issues a fresh call instead of joining the dead one.
        setup = """
let S = {channels: [{id: 1, enabled: true}]};
const chById = (id) => S.channels.find((c) => c.id === id);
const enabledToggles = new Map();
const calls = [];
const resolvers = [];
const api = {updateChannel: (id, body) => { calls.push(body.enabled); return new Promise((res, rej) => resolvers.push({res, rej})); }};
""" + grab("setChannelEnabled")
        got = self.run_js_async(setup, """
const tick = () => new Promise((r) => setTimeout(r, 0));
let rejected = "";
try {
  const p1 = setChannelEnabled(1, false);
  await tick();
  resolvers[0].rej(new Error("boom"));
  await p1;
} catch (e) { rejected = e.message; }
await tick();
const cleared = enabledToggles.size;
const afterReject = S.channels[0].enabled;
const p2 = setChannelEnabled(1, false);
await tick();
const callsAfterFresh = [...calls];
resolvers[1].res({enabled: false});
await p2;
await tick();
return [rejected, afterReject, cleared, callsAfterFresh, calls, S.channels[0].enabled, enabledToggles.size];""")
        self.assertEqual(got, ["boom", True, 0, [False, False], [False, False], False, 0])

    def test_sync_enabled_sets_every_enabled_switch_and_row_class(self):
        # Round 12: syncEnabled mirrors the stored channel onto every enabled switch and row on the
        # page, in both directions (off adds the disabled class, on removes it).
        setup = """
let S = {channels: [{id: 1, enabled: false}]};
const chById = (id) => S.channels.find((c) => c.id === id);
const switches = [{checked: true}, {checked: true}];
const toggles = [];
const rows = [{classList: {toggle(c, on) { toggles.push([c, on]); }}}];
const root = {};
const side = {checked: true};
const $ = (sel) => sel.startsWith("[data-side-on") ? side : null;
const $$ = (sel) => sel.includes("[data-enabled]") ? switches : rows;
""" + grab("syncEnabled")
        got = self.run_js(setup, """
syncEnabled(1);
const first = [switches.map((s) => s.checked), toggles.map((t) => [...t]), side.checked];
toggles.length = 0;
S.channels[0].enabled = true;
syncEnabled(1);
return [...first, switches.map((s) => s.checked), toggles.map((t) => [...t]), side.checked];""")
        self.assertEqual(got, [[False, False], [["disabled", True]], False, [True, True], [["disabled", False]], True])

    def test_play_first_refusal_names_each_way_a_stream_cannot_play_first(self):
        # Round 12: a stream that cannot play names why it will not play first (provider off, no longer
        # listed, FastChannels blocked, or changed under the panel), and a playable one refuses nothing.
        got = self.run_js(grab("playFirstRefusal"), """
return [playFirstRefusal({}), playFirstRefusal({provider_off: true}), playFirstRefusal({missing: true}),
  playFirstRefusal({fc_state: "blocked"}), playFirstRefusal({disabled: true})];""")
        self.assertEqual(got, [None,
                               ["That stream will not play first while its provider is off; showing the latest.",
                                "Provider switched off"],
                               ["That stream is no longer in its provider's list and will not play first; showing the latest.",
                                "Stream no longer listed"],
                               ["That stream is blocked by FastChannels and will not play first; showing the latest.",
                                "FastChannels blocked"],
                               ["That stream changed since the panel opened; showing the latest. Please try the edit again.",
                                "Streams changed elsewhere"]])

    def test_positional_lineups_and_auto_number_near_include_game_rows(self):
        # Round 12: positional lineups come from a view number note, a start number, or a switched-off
        # lineup (not a TV lineup's own numbers), and autoNumberNear holds game rows of a target's
        # lineups beside the channels sharing them, so numbers they hold clash and other lineups do not.
        # The clash checks run while tv's note is still empty; the note is filled in only at the end.
        # Round 13: a lineup with both a TV lineup and a start number ("both") is not positional from
        # its settings either: the TV lineup takes precedence, and unreadable TV numbers send coax's own.
        setup = """
let S = {
  channels: [
    {id: 1, number: "", lineups: ["tv"], enabled: true},
    {id: 2, number: "6000", lineups: ["tv"], enabled: true},
    {id: 3, number: "", lineups: ["main"], enabled: true},
    {id: 4, number: "6000", lineups: ["other"], enabled: true},
  ],
  lineups: [
    {id: "tv", number_lineup: "USA-X", channels: [1, 2]},
    {id: "main", start_number: 500, channels: [3]},
    {id: "other", channels: [4]},
    {id: "both", number_lineup: "USA-X", start_number: 300, channels: [3]},
  ],
  offLineups: new Set(["off1"]),
  view: {
    lineups: [{id: "tv", number_note: ""}, {id: "main", number_note: "start number"}, {id: "both", number_note: ""}],
    rows: [
      {lineup: "tv", number: "6001", game: true, channel: null},
      {lineup: "main", number: "6002", game: true, channel: null},
    ],
  },
};
""" + grab("positionalLineups") + grab("autoNumberNear") + grab("lineupsOf")
        got = self.run_js(setup, """
const before = [...positionalLineups()].sort();
const clash6000 = numberClashes([1], autoNumberNear([1]), 6000, 1, false, positionalLineups());
const clash6001 = numberClashes([1], autoNumberNear([1]), 6001, 1, false, positionalLineups());
const clash6002for1 = numberClashes([1], autoNumberNear([1]), 6002, 1, false, positionalLineups());
const clash6002for3 = numberClashes([3], autoNumberNear([3]), 6002, 1, false, positionalLineups());
S.view.lineups.find((l) => l.id === "tv").number_note = "Cable Town";
return [before, clash6000, clash6001, clash6002for1, clash6002for3, [...positionalLineups()].sort()];""")
        self.assertEqual(got, [["main", "off1"], ["6000"], ["6001"], [], [], ["main", "off1", "tv"]])


    def test_on_change_refreshes_the_view_when_a_queued_toggle_fails_after_one_landed(self):
        # Round 13: switching off then back on, with the second write failing after the first
        # landed, puts the switches back at the confirmed state and refreshes the lineup view
        # (tabs and counters moved with the landed write), not only the clicked switch.
        setup = """
const calls = [], errs = [], views = [];
const ch = { id: 1, enabled: true, streams: [] };
const chById = (id) => ch;
let S = { channels: [ch] };
const rows = [{ dataset: { id: "1" }, classList: { toggle: () => {} } }];
const enEls = [{ checked: true }, { checked: true }];
const $$ = (sel) => (sel.includes("[data-enabled]") ? enEls : rows);
const root = {};
const $ = () => null;
const enabledToggles = new Map();
const resolvers = [];
const api = { updateChannel: (id, body) => { calls.push([id, body]); return new Promise((res, rej) => resolvers.push({res, rej})); } };
const renderFrame = () => {};
const loadView = () => { views.push(1); };
const toastError = (w, e) => errs.push([w, e && e.message]);
""" + grab("setChannelEnabled") + grab("syncEnabled") + grab("onChange")
        got = self.run_js_async(setup, """
const tick = () => new Promise((r) => setTimeout(r, 0));
const off = { matches: (s) => s === "[data-enabled]", checked: false, closest: () => rows[0] };
const on = { matches: (s) => s === "[data-enabled]", checked: true, closest: () => rows[0] };
const p1 = onChange({ target: off });
const p2 = onChange({ target: on });
resolvers[0].res({enabled: false});
await tick(); await tick();
resolvers[1].rej(new Error("boom"));
await Promise.allSettled([p1, p2]);
return [calls, views.length, enEls.map((e) => e.checked), ch.enabled, errs.length];""")
        self.assertEqual(got[0], [[1, {"enabled": False}], [1, {"enabled": True}]])
        self.assertGreaterEqual(got[1], 1)
        self.assertEqual(got[2:], [[False, False], False, 2])

    def test_load_view_arms_the_recheck_only_after_a_slow_read_settles(self):
        # Round 13: the 6 s recheck timer starts when the read settles, so a read slower than the
        # interval is not superseded (and its answer discarded) by its own recheck.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let viewCalls = 0, renders = 0;
let release;
const api = { lineupView: () => { viewCalls++; return viewCalls === 1
  ? new Promise((r) => { release = r; }) : Promise.resolve({lineups: [], rows: [{key: "second"}]}); } };
const renderView = () => { renders++; };
const toastError = () => {};
let S = { sort: "manual", view: null };
const realSetTimeout = globalThis.setTimeout, realClearTimeout = globalThis.clearTimeout;
const timers = [];
""" + grab("loadView")
        got = self.run_js_async(setup, """
globalThis.setTimeout = (fn, ms) => { timers.push([fn, ms]); return 4242; };
globalThis.clearTimeout = () => {};
const tick = () => new Promise((r) => realSetTimeout(r, 10));
const pending = loadView();
await tick();
const during = [viewCalls, timers.length];
release({lineups: [], rows: [{key: "first"}]});
await pending;
const settled = [viewCalls, timers.length, timers[0] && timers[0][1], renders, S.view.rows[0].key];
const recheck = timers[0][0];
recheck();
await tick();
const done = [viewCalls, renders, S.view.rows[0].key, timers.length];
globalThis.setTimeout = realSetTimeout; globalThis.clearTimeout = realClearTimeout;
return [...during, ...settled, ...done];""")
        self.assertEqual(got, [1, 0, 1, 1, 6000, 1, "first", 2, 2, "second", 2])

    def test_grid_cell_that_already_plays_first_saves_nothing(self):
        # Round 13: a filled cell naming the stream that already plays first reports and saves
        # nothing, even with another playable stream from the provider behind it (the bulk
        # preview keeps its alternatives picker; a grid cell does not).
        ch = channel(1, "Raccoon Network HD", stream("p1", "10", disabled=True), stream("p1", "11"), stream("p1", "12"))
        sel = 'tr[data-id="1"] [data-grid-first=""][data-provider="p1"][data-stream="11"]'
        got = self.save_first_run(ch, "p1", {}, sel, shown="11")
        self.assertEqual(got, [
            ["getChannel", 1],
            ["toast", "Already first", "Raccoon Network HD already has Alpha TV first in its stream order.", "info", 2500],
            ["restore", sel],
        ])

    def test_set_channel_enabled_sends_the_queued_intent_after_the_page_closes(self):
        # Round 13: leaving the page mid-save (S gone) must not throw in chById or strand the
        # queued intent: the loop keeps each landed answer on its entry and still sends the latest.
        setup = """
let S = {channels: [{id: 1, enabled: true}]};
const kept = S.channels[0];
const chById = (id) => S.channels.find((c) => c.id === id);
const enabledToggles = new Map();
const calls = [];
const resolvers = [];
const api = {updateChannel: (id, body) => { calls.push(body.enabled); return new Promise((res, rej) => resolvers.push({res, rej})); }};
""" + grab("setChannelEnabled")
        got = self.run_js_async(setup, """
const tick = () => new Promise((r) => setTimeout(r, 0));
const p1 = setChannelEnabled(1, false);
const p2 = setChannelEnabled(1, true);
S = null;   // the page closed before the first answer lands
resolvers[0].res({enabled: false});
await tick(); await tick();
const during = [...calls];
resolvers[1].res({enabled: true});
const settled = await Promise.allSettled([p1, p2]);
return [during, calls, settled.map((s) => s.status), kept.enabled, enabledToggles.size];""")
        self.assertEqual(got, [[False, True], [False, True], ["fulfilled", "fulfilled"], True, 0])

    def test_set_channel_enabled_keeps_a_landed_answer_when_the_queued_one_fails(self):
        # Round 13: a queued write that fails rejects every waiter, but the answer that landed
        # before it stays assigned (the callers refresh the view from that confirmed state).
        setup = """
let S = {channels: [{id: 1, enabled: true}]};
const chById = (id) => S.channels.find((c) => c.id === id);
const enabledToggles = new Map();
const calls = [];
const resolvers = [];
const api = {updateChannel: (id, body) => { calls.push(body.enabled); return new Promise((res, rej) => resolvers.push({res, rej})); }};
""" + grab("setChannelEnabled")
        got = self.run_js_async(setup, """
const tick = () => new Promise((r) => setTimeout(r, 0));
const p1 = setChannelEnabled(1, false);
const p2 = setChannelEnabled(1, true);
resolvers[0].res({enabled: false});
await tick(); await tick();
resolvers[1].rej(new Error("boom"));
const settled = await Promise.allSettled([p1, p2]);
return [calls, S.channels[0].enabled, settled.map((s) => s.status), enabledToggles.size];""")
        self.assertEqual(got, [[False, True], False, ["rejected", "rejected"], 0])


    def test_lineup_header_reports_retired_extras_without_offering_sync(self):
        # Round 14: extras from a part the lineup no longer serves count as differences but are
        # reported apart, with no Sync button they could never clear; a syncable extra offers Sync.
        setup = """
const esc = (s) => String(s);
const fmtInt = (n) => String(n);
const fmtAgo = () => "just now";
const icon = () => "";
let S = { view: {checked: true, checked_at: 0, error: "",
    lineups: [{id: "main", name: "Main", added: true, number_note: ""}],
    rows: [], extra: [{lineup: "main", id: "coax-old", number: "41", name: "Old Hls", retired: "hls"}],
    not_sent: {}, others: [], matches: {}},
  channels: [], tab: "dvr", lineupNames: {main: "Main"}};
""" + grab("viewHeadHtml")
        got = self.run_js(setup, """
const retiredHtml = viewHeadHtml();
delete S.view.extra[0].retired;
const syncHtml = viewHeadHtml();
return [retiredHtml.includes("retired HLS source"), retiredHtml.includes('data-act="dvr-sync"'),
        syncHtml.includes('data-act="dvr-sync"'), retiredHtml.includes("1 difference")];""")
        # Round 22: the retired extra still counts as a difference (only its Sync is withheld).
        self.assertEqual(got, [True, False, True, True])

    def test_on_change_enabled_survives_the_page_closing_mid_save(self):
        # Round 14: leaving the page while a row toggle saves must not throw out of the handler
        # (chById reads S): the write lands server-side and the handler stops touching state.
        setup = """
const calls = [], errs = [];
const ch = { id: 1, enabled: true, streams: [] };
const chById = (id) => S.channels.find((c) => c.id === id);
let S = { channels: [ch] };
const rows = [{ dataset: { id: "1" }, classList: { toggle: () => {} } }];
const enEls = [{ checked: true }];
const $$ = (sel) => (sel.includes("[data-enabled]") ? enEls : rows);
const root = {};
const enabledToggles = new Map();
let release;
const api = { updateChannel: (id, body) => { calls.push([id, body]); return new Promise((res) => { release = res; }); } };
const renderFrame = () => {}, loadView = () => {};
const toastError = (w, e) => errs.push([w, e && e.message]);
""" + grab("setChannelEnabled") + grab("syncEnabled") + grab("onChange")
        got = self.run_js_async(setup, """
const t = { matches: (s) => s === "[data-enabled]", checked: false, closest: () => rows[0] };
const pending = onChange({ target: t });
S = null;   // the page closed before the answer lands
release({enabled: false});
await pending;
return [calls, errs];""")
        self.assertEqual(got, [[[1, {"enabled": False}]], []])


    def test_preview_picker_returning_to_its_default_restores_the_original_proposal(self):
        # Round 15, updated Round 16: with [disabled A, B, C] and B already playing first, choosing
        # C in the picker then switching back to B leaves the change at its proposed default order,
        # which Apply now recognizes as no save at all (no streamOrders, "Already first") instead
        # of submitting the stored order as a write that collapses duplicates.
        ch = channel(1, "Raccoon Network HD", stream("p2", "20", disabled=True), stream("p2", "21"),
                     stream("p2", "22"), stream("p1", "11"))
        setup = """
const calls = [];
const handlers = {};
const applyBtn = { disabled: false, onclick: null };
const check = { checked: true };
const toEl = { textContent: "" };
const el = { addEventListener(n, f) { handlers[n] = f; },
             querySelector: (s) => (s === "[data-uf]:checked" ? (check.checked ? check : null)
               : s === '[data-uf="0"]' ? check : toEl) };
const api = { getChannel: async (id) => ({ id, streams: [
    {provider: "p2", stream_id: "20", name: "Stream 20", disabled: true},
    {provider: "p2", stream_id: "21", name: "Stream 21"},
    {provider: "p2", stream_id: "22", name: "Stream 22"},
    {provider: "p1", stream_id: "11", name: "Stream 11"}] }),
  streamOrders: async (items) => { calls.push(["streamOrders", items]); return {updated: [1], stale: []}; } };
const busy = async (btn, fn) => { btn.disabled = true; try { return await fn(); } finally { btn.disabled = false; } };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const providerName = (provs, id) => ({ p1: "Alpha TV", p2: "Beta IPTV" })[id] || id;
const checkHtml = () => "";
const icon = () => "";
const esc = String;
const openModal = () => ({ el, close() { calls.push(["close"]); } });
const $ = () => applyBtn;
const reload = async () => { calls.push(["reload"]); return true; };
const autoMatch = () => {};
let S = { view: { matches: {} }, providers: [], channels: [] };
""" + grab("useFirstPreview")
        got = self.run_js_async(setup, """
useFirstPreview("p2", %s);
const sel = { dataset: { ufChoice: "0" }, value: "1" };
const pick = () => handlers.change({ target: { matches: () => false, closest: (s) => s === "[data-uf-choice]" ? sel : null } });
pick();
sel.value = "0";
pick();
await applyBtn.onclick({ currentTarget: applyBtn });
await new Promise((r) => setTimeout(r, 10));
return calls;""" % json.dumps([ch]))
        self.assertEqual(got, [["close"],
                               ["toast", "Already first", "Beta IPTV is already first in the stream order on the selected channels.", "info", 2500]])

    def test_overlapping_panel_reads_open_only_the_latest_panel(self):
        # Round 15, strengthened Round 16: A pending, B clicked, A clicked again: only the latest
        # read (the second A) owns the panel token, so exactly one panel opens however the reads
        # resolve -- and it shows the latest A read's order even when the older A read resolves last.
        setup = """
const calls = [], titles = [], resolvers = [];
let openedStreams = null, aCalls = 0;
const chA = { id: 1, name: "Raccoon A", streams: [] };
const chB = { id: 2, name: "Raccoon B", streams: [] };
const api = {
  getChannel: (id) => { const streams = id === 1 ? (aCalls++ === 0
      ? [{ provider: "p1", stream_id: "12", name: "B" }, { provider: "p1", stream_id: "11", name: "A" }]
      : [{ provider: "p1", stream_id: "11", name: "A" }, { provider: "p1", stream_id: "12", name: "B" }])
    : [{ provider: "p1", stream_id: "11", name: "A" }];
    return new Promise((res) => resolvers.push(() => res({ id, name: id === 1 ? "Raccoon A" : "Raccoon B", streams }))); },
  updateChannel: async (id, body) => { calls.push(["update", body]); return { id, streams: body.streams }; },
};
const orderList = (el, streams) => { openedStreams = streams.map((s) => s.name); return () => {}; };
const openModal = (opts) => { titles.push(opts.title);
  return { el: { classList: { add() {} }, addEventListener() {}, parentElement: { classList: { add() {} } } },
           close() { this.closed = true; } }; };
const switchHtml = () => "";
const icon = () => "";
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (what, err) => calls.push(["toastError", what, err && err.message]);
const settleHeld = () => {}, refreshPendingBar = () => {}, renderRows = () => {}, loadView = () => {};
const guideModal = () => {}, editModal = () => {}, lineupModal = () => {}, streamsModal = () => {};
const providerName = (provs, id) => id;
const chById = (id) => (id === 1 ? chA : chB);
let S = { providers: [], channels: [chA, chB], pending: new Map() };
const refKey = (s) => s.provider + ":" + s.stream_id;
""" + grab("const streamRefs") + grab("const allDisabled") + grab("const KEEP_ONE") + grab("playFirstRefusal") + grab("sidePanel")
        got = self.run_js_async(setup, """
const tick = () => new Promise((r) => setTimeout(r, 0));
const pA1 = sidePanel(chA);
const pB = sidePanel(chB);
const pA2 = sidePanel(chA);
resolvers[2]();   // the latest A read lands first and opens
await tick();
resolvers[1]();
resolvers[0]();   // the older A read lands last: superseded, must not overwrite or reopen
await Promise.allSettled([pA1, pB, pA2]);
return [titles, openedStreams, resolvers.length, chA.streams.map((s) => s.stream_id)];""")
        # Round 22: the superseded read must not overwrite the shared channel object either.
        self.assertEqual(got, [["Raccoon A"], ["A", "B"], 3, ["11", "12"]])


    def test_view_follow_pauses_while_hidden_and_refreshes_on_visible(self):
        # Round 16: the 300 s follow does not read while the tab is hidden (it re-arms), and
        # becoming visible refreshes at once instead of waiting out another interval.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let viewCalls = 0;
const api = { lineupView: async () => { viewCalls++; return { lineups: [], rows: [] }; } };
const renderView = () => {};
const toastError = () => {};
let S = { view: null };
const realSetTimeout = globalThis.setTimeout, realClearTimeout = globalThis.clearTimeout;
const timers = [], clears = [], registrations = [];
document.hidden = true;
// Round 18: record every registration (deduped by identity, as the DOM does): a fresh anonymous
// listener per re-arm would stack visibly here.
document.addEventListener = (t, f) => { if (!registrations.includes(f)) registrations.push(f); };
document.removeEventListener = (t, f) => { const i = registrations.indexOf(f); if (i >= 0) registrations.splice(i, 1); };
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
globalThis.setTimeout = (fn, ms) => { timers.push([fn, ms]); return timers.length; };
globalThis.clearTimeout = (id) => { clears.push(id); };
const tick = () => new Promise((r) => realSetTimeout(r, 10));
armViewFollow(S);
timers[timers.length - 1][0]();   // hidden: no read, re-armed, one listener
timers[timers.length - 1][0]();   // hidden again: still one listener, no stacking
const duringHidden = [viewCalls, timers.length, registrations.length];
document.hidden = false;
[...registrations].forEach((f) => f());
await tick();
globalThis.setTimeout = realSetTimeout; globalThis.clearTimeout = realClearTimeout;
return [...duringHidden, viewCalls, registrations.length];""")
        # Round 31: the listener is registered at arm time and the refreshed read re-arms it (one, deduped).
        self.assertEqual(got, [0, 3, 1, 1, 1])

    def test_editable_number_shows_the_lineup_rows_number(self):
        # Round 16: an editable row's box shows the number the lineup sends (the view row's), as
        # read-only rows already do, not the channel's own stored number when they differ.
        setup = """
const esc = String;
let S = { view: { lineups: [{ id: "main", number_note: "" }] } };
""" + grab("numberCellHtml")
        got = self.run_js(setup, """
return numberCellHtml({ name: "X", number: "5" }, { row: { number: "77", lineup: "main" } });""")
        self.assertIn('value="77"', got)

    def test_auto_number_defaults_to_the_channels_shown_not_the_filtered_lineup(self):
        # Round 16 (CR major): the page's lineup filter no longer preselects that lineup in the
        # dialog; the default scope is the channels shown, as the dialog says. Naming the lineup
        # explicitly (the stubbed select value below) still captures all its members.
        chans = [{"id": 1, "number": "", "lineups": ["main"]}, {"id": 3, "number": "", "lineups": ["main"]}]
        setup = """
const calls = [];
const channels = %s;
const okBtn = { onclick: null };
const stubs = { "#anLineup": { value: "" }, "#anShared": { textContent: "" }, "#anStart": { value: "10" },
  "#anStep": { value: "1" }, "#anOnly": { checked: false }, "[data-ok]": okBtn };
const $ = (sel) => stubs[sel];
const openModal = (o) => { if (o.body.includes('value="main" selected')) stubs["#anLineup"].value = "main";
  return { el: { addEventListener() {} }, close() {} }; };
const switchHtml = () => "";
const icon = () => "";
const esc = String;
const busy = async (b, fn) => { await fn(); };
const shownUnder = () => "";
const sorter = () => () => 0;
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const api = { autonumber: async (b) => { calls.push(["autonumber", b]); return { numbers: {} }; } };
const visibleChannels = () => [channels[0]];
const lineupsOf = (c) => c.lineups || [];
const chById = (id) => channels.find((c) => c.id === id);
const renderRows = () => {}, loadView = () => {};
let S = { selected: new Set(), view: null, lineup: "main", filter: "all", q: "",
  lineups: [{ id: "main", channels: [1, 3] }], channels, offLineups: new Set(), pending: new Map() };
""" % json.dumps(chans) + grab("positionalLineups") + grab("autoNumberNear") + grab("autoNumberModal")
        got = self.run_js_async(setup, """
autoNumberModal();
await okBtn.onclick({ currentTarget: okBtn });
stubs["#anLineup"].value = "main";
stubs["#anLineup"].onchange();
await okBtn.onclick({ currentTarget: okBtn });
return calls.filter((c) => c[0] === "autonumber");""")
        self.assertEqual(got, [["autonumber", {"start": 10, "step": 1, "ids": [1], "only_enabled": False}],
                               ["autonumber", {"start": 10, "step": 1, "ids": [1, 3], "only_enabled": False}]])

    def test_preview_apply_refuses_a_first_stream_blocked_since_the_preview(self):
        # Round 16: bulk Apply re-reads fresh; a planned first stream FastChannels has since
        # blocked (fc_state on the fresh read) is refused, as the side panel refuses it.
        ch = channel(1, "Raccoon Network HD", stream("p1", "11"), stream("p2", "21"))
        setup = """
const calls = [];
const handlers = {};
const applyBtn = { disabled: false, onclick: null };
const check = { checked: true };
const toEl = { textContent: "" };
const el = { addEventListener(n, f) { handlers[n] = f; },
             querySelector: (s) => (s === "[data-uf]:checked" ? (check.checked ? check : null)
               : s === '[data-uf="0"]' ? check : toEl) };
const api = { getChannel: async (id) => ({ id, streams: [
    {provider: "p1", stream_id: "11", name: "Stream 11"},
    {provider: "p2", stream_id: "21", name: "Stream 21", fc_state: "inactive"}] }),
  streamOrders: async (items) => { calls.push(["streamOrders", items]); return {updated: [1], stale: []}; } };
const busy = async (btn, fn) => { btn.disabled = true; try { return await fn(); } finally { btn.disabled = false; } };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const providerName = (provs, id) => ({ p1: "Alpha TV", p2: "Beta IPTV" })[id] || id;
const checkHtml = () => "";
const icon = () => "";
const esc = String;
const openModal = () => ({ el, close() { calls.push(["close"]); } });
const $ = () => applyBtn;
const reload = async () => { calls.push(["reload"]); return true; };
const autoMatch = () => {};
let S = { view: { matches: {} }, providers: [], channels: [] };
""" + grab("useFirstPreview")
        got = self.run_js_async(setup, """
useFirstPreview("p2", %s);
await applyBtn.onclick({ currentTarget: applyBtn });
await new Promise((r) => setTimeout(r, 10));
return calls;""" % json.dumps([ch]))
        self.assertEqual(got, [["close"],
                               ["toast", "Some channels changed",
                                "Raccoon Network HD was not updated because the streams changed since the preview. Showing the latest.",
                                "warn", 8000],
                               ["reload"]])


    def test_preview_apply_snapshots_proposals_and_allows_additions(self):
        # Round 17 (CR major): Apply snapshots the proposed orders before its fresh reads, so a
        # picker change mid-read cannot alter what is submitted; and a planned addition whose
        # provider is still absent from the fresh channel submits for the endpoint to judge.
        ch_add = channel(1, "Raccoon Network HD", stream("p1", "11"))
        ch_move = channel(2, "Cat Courtroom", stream("p1", "12"), stream("p2", "21"), stream("p2", "22"))
        setup = """
const calls = [];
const handlers = {};
const applyBtn = { disabled: false, onclick: null };
const check = { checked: true };
const toEl = { textContent: "" };
const el = { addEventListener(n, f) { handlers[n] = f; },
             querySelector: (s) => (s === "[data-uf]:checked" ? (check.checked ? check : null)
               : (s === '[data-uf="0"]' || s === '[data-uf="1"]') ? check : toEl) };
let releaseReads;
const gate = new Promise((r) => { releaseReads = r; });
const api = { getChannel: (id) => gate.then(() => ({ id, streams: id === 1
    ? [{provider: "p1", stream_id: "11", name: "Stream 11"}]
    : [{provider: "p1", stream_id: "12", name: "Stream 12"}, {provider: "p2", stream_id: "21", name: "Stream 21"},
       {provider: "p2", stream_id: "22", name: "Stream 22"}] })),
  streamOrders: async (items) => { calls.push(["streamOrders", items]); return {updated: [1, 2], stale: []}; } };
const busy = async (btn, fn) => { btn.disabled = true; try { return await fn(); } finally { btn.disabled = false; } };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const providerName = (provs, id) => ({ p1: "Alpha TV", p2: "Beta IPTV" })[id] || id;
const checkHtml = () => "";
const icon = () => "";
const esc = String;
const openModal = () => ({ el, close() { calls.push(["close"]); } });
const $ = () => applyBtn;
const reload = async () => { calls.push(["reload"]); return true; };
const autoMatch = () => {};
let S = { view: { matches: {"1": {"p2": [{"stream_id": "21", "name": "Stream 21"}]}} }, providers: [], channels: [] };
""" + grab("useFirstPreview")
        got = self.run_js_async(setup, """
useFirstPreview("p2", %s);
const done = applyBtn.onclick({ currentTarget: applyBtn });
await new Promise((r) => setTimeout(r, 10));
const sel = { dataset: { ufChoice: "1" }, value: "1" };
handlers.change({ target: { matches: () => false, closest: (s) => s === "[data-uf-choice]" ? sel : null } });
releaseReads();
await done;
await new Promise((r) => setTimeout(r, 10));
return calls;""" % json.dumps([ch_add, ch_move]))
        self.assertEqual(got[0], ["streamOrders", [
            {"id": 1, "was": [{"provider": "p1", "stream_id": "11"}],
             "streams": [{"provider": "p2", "stream_id": "21"}, {"provider": "p1", "stream_id": "11"}]},
            {"id": 2, "was": [{"provider": "p1", "stream_id": "12"}, {"provider": "p2", "stream_id": "21"},
                              {"provider": "p2", "stream_id": "22"}],
             "streams": [{"provider": "p2", "stream_id": "21"}, {"provider": "p1", "stream_id": "12"},
                         {"provider": "p2", "stream_id": "22"}]}]])

    def test_load_view_refreshes_the_channel_list_for_new_rows(self):
        # Round 17, updated Round 18: a follow read (depth 2) carrying a row for a channel added
        # elsewhere refreshes through reload() (its one reconciliation path), once per staleness.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let reloadCalls = 0;
const api = {
  lineupView: async () => ({ lineups: [], rows: [{ key: "main:coax-9", lineup: "main", channel: 9, game: false, number: "40", name: "New", station: "", diff: [] }], not_sent: {"1": "no_lineup"} }),
};
const reload = async () => { reloadCalls++; S.channels = [{ id: 1 }, { id: 9, name: "New" }]; return true; };
const renderView = () => {};
const toastError = () => {};
let S = { channels: [{ id: 1 }], view: null };
globalThis.setTimeout = () => 4242;
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
await loadView(2);
const first = [S.channels.map((c) => c.id), reloadCalls];
await loadView(2);
return [...first, reloadCalls, S.view.rows[0].channel];""")
        self.assertEqual(got, [[1, 9], 1, 1, 9])

    def test_load_view_follow_refreshes_when_a_channel_was_deleted_elsewhere(self):
        # Round 18, strengthened Round 19: the channel is in no view this page has read (deleted
        # before the depth-1 recheck replaced S.view) but still in S.channels, so detection must
        # compare against S.channels, not the previous view.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let reloadCalls = 0;
const api = { lineupView: async () => ({ lineups: [], rows: [], not_sent: {} }) };
const reload = async () => { reloadCalls++; S.channels = []; S.view = { lineups: [], rows: [], not_sent: {} }; return true; };
const renderView = () => {};
const toastError = () => {};
let S = { channels: [{ id: 1 }], view: { lineups: [], rows: [], not_sent: {} } };
globalThis.setTimeout = () => 4242;
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
await loadView(2);
await loadView(2);
return [reloadCalls, S.channels.length, S.view.rows.length];""")
        self.assertEqual(got, [1, 0, 0])


    def test_order_list_drag_reapplies_its_anchor_after_a_rebuild(self):
        # Round 18: C dragged before B while a save is pending; the save's rebuild restores the
        # stored order under the drag, and rebind reapplies the intended anchor (C after A)
        # instead of dropping C back at its stored place for the pointerup to append.
        setup = self.ORDERLIST_DOM + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const onOp = (op) => ops.push(op);
const streams = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p1", stream_id: "12", name: "B" },
  { provider: "p1", stream_id: "13", name: "C" },
];
const draw = orderList(el, streams, { onOp });
let threw = false;
try {
  listHandlers.pointerdown({ target: { closest: (s) => (s === ".backup-item" ? { dataset: { i: "2" } } : null) },
    button: 0, clientY: 42, pointerId: 1 });
  listHandlers.pointermove({ pointerId: 1, clientY: 47, preventDefault() {} });
  listHandlers.pointermove({ pointerId: 1, clientY: 15, preventDefault() {} });   // C before B
  const fresh = [{ provider: "p1", stream_id: "11", name: "A" }, { provider: "p1", stream_id: "12", name: "B" },
                 { provider: "p1", stream_id: "13", name: "C" }];
  streams.splice(0, streams.length, ...fresh);   // the pending save's rebuild, stored order
  draw();
  listHandlers.pointerup({ pointerId: 1 });
} catch (e) { threw = true; }
return [threw, ops, streams.map((s) => s.name)];""")
        self.assertEqual(got, [False, [{"type": "move", "key": "p1:13", "occ": 0, "wasDisabled": False,
                                        "baseCount": 1, "baseSig": "p1:11,p1:12,p1:13",
                                        "beforeKey": "p1:12", "beforeOcc": 0, "beforeDisabled": False,
                                        "beforeCount": 1}],
                               ["A", "C", "B"]])

    def test_preview_apply_reports_a_failed_fresh_read_without_saving(self):
        # Round 18: a fresh read that fails (not a deletion) aborts Apply with the real error:
        # nothing is submitted, the dialog stays open and Apply is re-enabled for a retry.
        ch = channel(1, "Raccoon Network HD", stream("p1", "11"), stream("p2", "21"))
        setup = """
const calls = [];
const handlers = {};
const applyBtn = { disabled: false, onclick: null };
const check = { checked: true };
const toEl = { textContent: "" };
const el = { addEventListener(n, f) { handlers[n] = f; },
             querySelector: (s) => (s === "[data-uf]:checked" ? (check.checked ? check : null)
               : s === '[data-uf="0"]' ? check : toEl) };
const api = { getChannel: async (id) => { throw new Error("boom"); },
              streamOrders: async (items) => { calls.push(["streamOrders", items]); return {updated: [], stale: []}; } };
const busy = async (btn, fn) => { btn.disabled = true; try { return await fn(); } finally { btn.disabled = false; } };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (what, err) => calls.push(["toastError", what, err && err.message]);
const providerName = (provs, id) => ({ p1: "Alpha TV", p2: "Beta IPTV" })[id] || id;
const checkHtml = () => "";
const icon = () => "";
const esc = String;
const openModal = () => ({ el, close() { calls.push(["close"]); } });
const $ = () => applyBtn;
const reload = async () => { calls.push(["reload"]); return true; };
const autoMatch = () => {};
let S = { view: { matches: {} }, providers: [], channels: [] };
""" + grab("useFirstPreview")
        got = self.run_js_async(setup, """
useFirstPreview("p2", %s);
await applyBtn.onclick({ currentTarget: applyBtn });
await new Promise((r) => setTimeout(r, 10));
return [calls, applyBtn.disabled];""" % json.dumps([ch]))
        self.assertEqual(got, [[["toastError", "Could not load the channel", "boom"]], False])

    def test_preview_apply_skips_a_channel_deleted_since_the_preview(self):
        # Round 18: a 404 fresh read is a deleted channel: it is reported stale and skipped,
        # the remaining checked channels still save in the same Apply.
        ch1 = channel(1, "Raccoon Network HD", stream("p1", "11"))
        ch2 = channel(2, "Cat Courtroom", stream("p1", "12"), stream("p2", "22"))
        setup = """
const calls = [];
const handlers = {};
const applyBtn = { disabled: false, onclick: null };
const check = { checked: true };
const toEl = { textContent: "" };
const el = { addEventListener(n, f) { handlers[n] = f; },
             querySelector: (s) => (s === "[data-uf]:checked" ? (check.checked ? check : null)
               : (s === '[data-uf="0"]' || s === '[data-uf="1"]') ? check : toEl) };
const api = { getChannel: async (id) => {
    if (id === 1) throw Object.assign(new Error("gone"), {status: 404});
    return { id, streams: [{provider: "p1", stream_id: "12", name: "Stream 12"},
                           {provider: "p2", stream_id: "22", name: "Stream 22"}] }; },
  streamOrders: async (items) => { calls.push(["streamOrders", items]); return {updated: [2], stale: []}; } };
const busy = async (btn, fn) => { btn.disabled = true; try { return await fn(); } finally { btn.disabled = false; } };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (what, err) => calls.push(["toastError", what, err && err.message]);
const providerName = (provs, id) => ({ p1: "Alpha TV", p2: "Beta IPTV" })[id] || id;
const checkHtml = () => "";
const icon = () => "";
const esc = String;
const openModal = () => ({ el, close() { calls.push(["close"]); } });
const $ = () => applyBtn;
const reload = async () => { calls.push(["reload"]); return true; };
const autoMatch = () => {};
let S = { view: { matches: {"1": {"p2": [{"stream_id": "21", "name": "Stream 21"}]}} }, providers: [], channels: [] };
""" + grab("useFirstPreview")
        got = self.run_js_async(setup, """
useFirstPreview("p2", %s);
await applyBtn.onclick({ currentTarget: applyBtn });
await new Promise((r) => setTimeout(r, 10));
return calls;""" % json.dumps([ch1, ch2]))
        self.assertEqual(got, [
            ["streamOrders", [{"id": 2,
                                "was": [{"provider": "p1", "stream_id": "12"}, {"provider": "p2", "stream_id": "22"}],
                                "streams": [{"provider": "p2", "stream_id": "22"}, {"provider": "p1", "stream_id": "12"}]}]],
            ["close"],
            ["toast", "Some channels changed",
             "Raccoon Network HD was not updated because the streams changed since the preview. Showing the latest.",
             "warn", 8000],
            ["reload"]])


    def test_load_view_follow_refreshes_for_not_sent_additions_and_enabled_changes(self):
        # Round 19: a channel added elsewhere that the view reports only in not_sent, and channels
        # whose enabled state flipped elsewhere (rows -> not_sent "off" and back), both refresh
        # the list through reload(), once the reconciled list matches the view again.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let reloadCalls = 0;
const api = { lineupView: async () => ({ lineups: [],
  rows: [{ key: "main:coax-2", lineup: "main", channel: 2, game: false, number: "42", name: "Two", station: "", diff: [] }],
  not_sent: {"1": "off", "9": "no_lineup"} }) };
const reload = async () => { reloadCalls++;
  S.channels = [{ id: 1, enabled: false }, { id: 2, enabled: true, name: "Two" }, { id: 9, enabled: true }]; return true; };
const renderView = () => {};
const toastError = () => {};
let S = { channels: [{ id: 1, enabled: true }, { id: 2, enabled: false }], view: null };
globalThis.setTimeout = () => 4242;
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
await loadView(2);
await loadView(2);
return [reloadCalls, S.channels.map((c) => c.id)];""")
        self.assertEqual(got, [1, [1, 2, 9]])

    def test_preview_apply_accepts_any_playable_copy_of_the_selected_stream(self):
        # Round 19: the fresh list holds the selected stream twice (disabled copy first, enabled
        # second): the enabled copy plays, so Apply submits instead of reporting stale.
        ch = channel(1, "Raccoon Network HD", stream("p1", "11"), stream("p2", "21", disabled=True), stream("p2", "21"))
        setup = """
const calls = [];
const handlers = {};
const applyBtn = { disabled: false, onclick: null };
const check = { checked: true };
const toEl = { textContent: "" };
const el = { addEventListener(n, f) { handlers[n] = f; },
             querySelector: (s) => (s === "[data-uf]:checked" ? (check.checked ? check : null)
               : s === '[data-uf="0"]' ? check : toEl) };
const api = { getChannel: async (id) => ({ id, streams: [
    {provider: "p1", stream_id: "11", name: "Stream 11"},
    {provider: "p2", stream_id: "21", name: "Stream 21", disabled: true},
    {provider: "p2", stream_id: "21", name: "Stream 21"}] }),
  streamOrders: async (items) => { calls.push(["streamOrders", items]); return {updated: [1], stale: []}; } };
const busy = async (btn, fn) => { btn.disabled = true; try { return await fn(); } finally { btn.disabled = false; } };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (what, err) => calls.push(["toastError", what, err && err.message]);
const providerName = (provs, id) => ({ p1: "Alpha TV", p2: "Beta IPTV" })[id] || id;
const checkHtml = () => "";
const icon = () => "";
const esc = String;
const openModal = () => ({ el, close() { calls.push(["close"]); } });
const $ = () => applyBtn;
const reload = async () => { calls.push(["reload"]); return true; };
const autoMatch = () => {};
let S = { view: { matches: {} }, providers: [], channels: [] };
""" + grab("useFirstPreview")
        got = self.run_js_async(setup, """
useFirstPreview("p2", %s);
await applyBtn.onclick({ currentTarget: applyBtn });
await new Promise((r) => setTimeout(r, 10));
return calls;""" % json.dumps([ch]))
        self.assertEqual(got[0], ["streamOrders", [{
            "id": 1,
            "was": [{"provider": "p1", "stream_id": "11"},
                    {"provider": "p2", "stream_id": "21", "disabled": True},
                    {"provider": "p2", "stream_id": "21"}],
            "streams": [{"provider": "p2", "stream_id": "21"}, {"provider": "p1", "stream_id": "11"}]}]])

    def test_open_catalog_frame_puts_inert_on_the_page_not_the_panel(self):
        # Round 19: rendering the real frame with the catalog open puts inert on the page head
        # and the channels card (the toolbar and rows behind the panel), never on the panel.
        setup = """
const root = { _html: "", set innerHTML(v) { this._html = v; }, get innerHTML() { return this._html; } };
const esc = String;
const icon = () => "";
const checkHtml = (checked, attrs = "") => `<input type="checkbox" ${attrs}>`;
const counters = () => ({});
const countersHtml = () => "", viewHeadHtml = () => "", segBtn = () => "", sortOpts = () => "";
const groupOpts = () => "", pendingBar = () => "", selectionBar = () => "";
const selectionBarVisible = () => false;
const catalogHtml = () => "<div>CATMARK</div>", skeletonRows = () => "";
const wireFrame = () => {}, renderRows = () => {};
const onProviders = () => [];
let S = { cat: { open: true }, config: null, lineups: [], lineup: "", q: "", mode: "list",
  narrow: { matches: false }, tab: "dvr", view: {}, pending: new Map(), loading: true,
  channels: [], providers: [], selected: new Set(), sort: "manual", filter: "all", group: "" };
""" + grab("othersTab") + grab("const gridOn") + grab("frameSignature") + grab("renderFrameInner")
        html = self.run_js(setup, """
renderFrameInner();
return root.innerHTML;""")
        head = re.search(r'<div class="page-head"[^>]*>', html)
        card = re.search(r'<section class="card channels-card"[^>]*>', html)
        panel = re.search(r'<section class="card catalog cat-panel"[^>]*>', html)
        self.assertIsNotNone(head)
        self.assertIn("inert", head.group(0))
        self.assertIsNotNone(card)
        self.assertIn("inert", card.group(0))
        self.assertIsNotNone(panel)
        self.assertNotIn("inert", panel.group(0))
        self.assertIn("CATMARK", html)


    def test_order_list_drag_cancels_when_the_anchors_copies_change(self):
        # Round 20, sharpened Round 22: dragging A after the first B (anchor copies "00"); a
        # rebuild with one B removed leaves "0", so the anchor set changed under the drag: it
        # cancels and emits no move. (Occurrence alone would still find the remaining B and
        # emit the move, which is why this scenario discriminates the frag check.)
        setup = self.ORDERLIST_DOM + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const onOp = (op) => ops.push(op);
const streams = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p1", stream_id: "12", name: "B" },
  { provider: "p1", stream_id: "13", name: "C" },
  { provider: "p1", stream_id: "12", name: "B" },
];
const draw = orderList(el, streams, { onOp });
let threw = false;
try {
  listHandlers.pointerdown({ target: { closest: (s) => (s === ".backup-item" ? { dataset: { i: "0" } } : null) },
    button: 0, clientY: 10, pointerId: 1 });
  listHandlers.pointermove({ pointerId: 1, clientY: 35, buttons: 1, preventDefault() {} });   // A after first B
  const fresh = [{ provider: "p1", stream_id: "11", name: "A" }, { provider: "p1", stream_id: "13", name: "C" },
                 { provider: "p1", stream_id: "12", name: "B" }];
  streams.splice(0, streams.length, ...fresh);
  draw();
  listHandlers.pointerup({ pointerId: 1 });
} catch (e) { threw = true; }
return [threw, ops, streams.map((s) => s.name)];""")
        self.assertEqual(got, [False, [], ["A", "C", "B"]])

    def test_load_view_follow_failed_reload_keeps_view_and_flips_reconcile_again(self):
        # Round 20: (a) a failed quiet reload still applies the follow view and retries next
        # follow; (b) an enabled flip back without a clean follow in between still reconciles
        # (its token differs from the stored one); (c) after a clean follow the same flip
        # reconciles again (the key was cleared).
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let reloadCalls = 0, failFirst = true;
let view = { lineups: [], rows: [], not_sent: {"1": "off"} };
const api = { lineupView: async () => view };
const reload = async () => { reloadCalls++;
  if (failFirst) { failFirst = false; return false; }
  S.channels = view.rows.filter((r) => r.channel != null)
    .map((r) => ({ id: r.channel, enabled: true, name: r.name }))
    .concat(Object.keys(view.not_sent).map((k) => ({ id: Number(k), enabled: view.not_sent[k] !== "off", name: "Ch" + k })));
  return true; };
const renderView = () => {};
const toastError = () => {};
const row1 = { key: "main:coax-1", lineup: "main", channel: 1, game: false, number: "40", name: "Ch1", station: "", diff: [] };
let S = { channels: [{ id: 1, enabled: true, name: "Ch1" }], view: null };
globalThis.setTimeout = () => 4242;
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
const seen = [];
await loadView(2); seen.push([reloadCalls, S.view.not_sent["1"], S.channels[0].enabled]);   // fail: view kept
await loadView(2); seen.push([reloadCalls, S.channels[0].enabled]);                          // retry succeeds
view = { lineups: [], rows: [row1], not_sent: {} };
await loadView(2); seen.push([reloadCalls, S.channels[0].enabled]);                          // flip back: reconciles
await loadView(2); seen.push([reloadCalls, S.channels[0].enabled]);                          // clean: key cleared
view = { lineups: [], rows: [], not_sent: {"1": "off"} };
await loadView(2); seen.push([reloadCalls, S.channels[0].enabled]);                          // same flip again: reconciles
return seen;""")
        self.assertEqual(got, [[1, "off", True], [2, False], [3, True], [3, True], [4, False]])

    def test_catalog_retry_reloads_the_same_page_without_clearing_selections(self):
        # Round 20: Retry calls loadCatalog directly (same provider/group/q/offset), so a failed
        # page 2 load keeps page 1 selections; it does not dispatch a search input event.
        setup = """
const calls = [], renders = [];
const api = { streams: async (b) => { calls.push(b); return { items: [], total: 0 }; } };
const normalizePage = (r) => r;
const renderCatalogList = () => renders.push(1);
let catSeq = 0;
const PER_PAGE = 100;
const busy = async (btn, fn) => { await fn(); };
const toast = () => {}, toastError = () => {};
let S = { cat: { open: true, provider: "p1", group: "News", q: "ado", offset: 100, loading: false,
                 error: "boom", items: [], total: 0, selected: new Map([["k1", {stream_id: "1"}]]) },
  providers: [], view: null };
const a = { dataset: { act: "cat-retry" }, closest: (s) => (s === "[data-act]" ? a : null) };
""" + grab("loadCatalog") + grab("onClick")
        got = self.run_js_async(setup, """
await onClick({ target: { matches: () => false, closest: (s) => (s === "[data-act]" ? a : null) } });
return [calls, S.cat.offset, S.cat.selected.size, S.cat.error];""")
        self.assertEqual(got, [[{"provider": "p1", "group": "News", "q": "ado", "offset": 100, "limit": 100}], 100, 1, None])


    def test_load_view_follow_notices_a_rename_and_an_enable_reported_only_as_not_sent(self):
        # Round 21: the follow detects (a) a channel switched on elsewhere that the view lists
        # only in not_sent (no_lineup, not a row), and (b) a rename elsewhere (row name differs),
        # each reconciling exactly once.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let reloadCalls = 0;
let view = { lineups: [], rows: [], not_sent: {"1": "no_lineup"} };
const api = { lineupView: async () => view };
const reload = async () => { reloadCalls++;
  S.channels = view.rows.filter((r) => r.channel != null)
    .map((r) => ({ id: r.channel, enabled: true, name: r.name }))
    .concat(Object.keys(view.not_sent).map((k) => ({ id: Number(k), enabled: true, name: "Ch" + k })));
  return true; };
const renderView = () => {};
const toastError = () => {};
let S = { channels: [{ id: 1, enabled: false, name: "Old" }], view: null };
globalThis.setTimeout = () => 4242;
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
const seen = [];
await loadView(2); seen.push(reloadCalls);   // enabled elsewhere, listed only as not_sent
view = { lineups: [], rows: [{ key: "main:coax-1", lineup: "main", channel: 1, game: false, number: "40", name: "New", station: "", diff: [] }], not_sent: {} };
await loadView(2); seen.push(reloadCalls);   // renamed elsewhere
await loadView(2); seen.push(reloadCalls);   // clean now
return [...seen, S.channels[0].name, S.channels[0].enabled];""")
        self.assertEqual(got, [1, 2, 2, "New", True])

    def test_quiet_reload_does_not_toast_for_its_own_view_read(self):
        # Round 21: reload(true) passes quiet into its loadView(0), so a failed view read there
        # stays silent; a plain reload() still reports it.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let reloadSeq = 0;
let followSt = null;
const toasts = [];
const api = {
  listChannels: async () => [],
  lineupView: async () => { throw new Error("boom"); },
};
const loadProviders = async () => [], loadLineups = async () => [], loadConfig = async () => null;
const setLineups = () => {}, settleHeld = () => {}, renderFrame = () => {}, renderView = () => {};
const toastError = (what, err) => toasts.push([what, err && err.message]);
const draft = { loaded: false };
let S = { channels: [], view: { rows: [] } };
const realSetTimeout = globalThis.setTimeout;
globalThis.setTimeout = () => 4242;
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView") + grab("reload")
        got = self.run_js_async(setup, """
const tick = () => new Promise((r) => realSetTimeout(r, 10));
await reload(true);
await tick();
const quietToasts = toasts.length;
S.view = { rows: [] };
await reload(false);
await tick();
return [quietToasts, toasts];""")
        self.assertEqual(got, [0, [["Could not read the lineup", "boom"]]])

    def test_unmount_removes_the_follow_visibility_listener(self):
        # Round 21: leaving the page removes the hidden-tab listener and clears followSt, so it
        # cannot fire a view read against a later page state. (unmount is a one-liner, so grab()
        # cannot take it; the line is lifted whole.)
        unmount_src = re.search(r"^export function unmount\(.*$", read("pages", "channels.js"), re.M).group(0) \
            .replace("export function", "function")
        setup = """
let viewTimer = null;
let amTimer = null;
let followSt = null;
const registrations = [];
document.hidden = true;
document.addEventListener = (t, f) => { if (!registrations.includes(f)) registrations.push(f); };
document.removeEventListener = (t, f) => { const i = registrations.indexOf(f); if (i >= 0) registrations.splice(i, 1); };
document.querySelector = () => null;
const timers = [];
globalThis.setTimeout = (fn, ms) => { timers.push([fn, ms]); return timers.length; };
globalThis.clearTimeout = () => {};
let S = { narrow: { removeEventListener() {} } };
const onNarrow = () => {};
""" + grab("shellInert") + grab("onFollowVisible") + grab("armViewFollow") + unmount_src
        got = self.run_js(setup, """
armViewFollow(S);
timers[timers.length - 1][0]();   // hidden: listener registered, timer re-armed
const during = registrations.length;
unmount();
return [during, registrations.length, followSt === null, S === null];""")
        self.assertEqual(got, [1, 0, True, True])














    def test_abandoned_mount_stops_before_catalog_work(self):
        # Rounds 37/40: leaving while mount's reload is pending (S replaced/null) stops the mount
        # continuation before it touches catalog state for the new visit — including when the
        # abandonment lands during the catalog-groups load itself.
        mount_src = re.search(r"export async function mount\(.*?^}\n", read("pages", "channels.js"), re.S | re.M).group(0) \
            .replace("export ", "")
        sel_decl = re.search(r"^let selAnchor.*$", read("pages", "channels.js"), re.M).group(0)
        setup = """
let S = null;
let root = null;
let rowDrag = false;
%s
let draft = null;
const calls = [];
const resolvers = [];
const freshState = () => ({cat: {open: false}});
const matchMedia = () => ({addEventListener() {}});
const onNarrow = () => {};
const newDraft = () => ({loaded: false});
const renderFrame = () => calls.push(["render"]);
const reload = () => { calls.push(["reload"]); return new Promise((r) => resolvers.push(r)); };
const loadDraft = async () => {}, offerUnsaved = () => {}, watchAutoMatch = () => {};
const groupsResolvers = [];
const loadCatalogGroups = () => { calls.push(["catalogGroups"]); return new Promise((r) => groupsResolvers.push(r)); },
      loadCatalog = () => calls.push(["catalog"]);
const mountStrict = eval('"use strict"; (' + %s + ')');
""" % (sel_decl, json.dumps(mount_src))
        got = self.run_js_async(setup, """
const p = mountStrict({});
S = null;   // unmount lands while reload is pending
resolvers[0](false);
await p;
const first = calls.slice();
calls.length = 0;
const tick = () => new Promise((r) => setTimeout(r, 10));
const p2 = mountStrict({});
resolvers[1](true);
await tick(); await tick();   // reaches the pending catalog-groups load
S = null;   // unmount lands during it: the continuation must not load the catalog
groupsResolvers[0]();
await p2;
return [first, calls];""")
        self.assertEqual(got, [[["render"], ["reload"]],
                               [["render"], ["reload"], ["render"], ["catalogGroups"]]])

    def test_mount_runs_under_strict_mode_and_resets_the_anchor(self):
        # Round 22: mount() of the real module body under strict semantics (an assignment to an
        # undeclared name throws there, as it does in the browser module): it completes, resets
        # the Shift anchor, and reaches reload.
        mount_src = re.search(r"export async function mount\(.*?^}\n", read("pages", "channels.js"), re.S | re.M).group(0) \
            .replace("export ", "")
        # Round 23: the module's own selAnchor declaration, not a harness shadow: losing the
        # declaration in channels.js makes the strict mount() throw on the reset.
        sel_decl = re.search(r"^let selAnchor.*$", read("pages", "channels.js"), re.M).group(0)
        setup = """
let S = null;
let root = null;
let rowDrag = false;
%s
selAnchor = "main:coax-1";
let draft = null;
const calls = [];
const freshState = () => ({cat: {open: false}});
const matchMedia = () => ({addEventListener() {}});
const onNarrow = () => {};
const newDraft = () => ({loaded: false});
const renderFrame = () => calls.push(["render"]);
const reload = async () => { calls.push(["reload"]); return false; };
const loadDraft = async () => {}, offerUnsaved = () => {}, watchAutoMatch = () => {};
const loadCatalogGroups = async () => {}, loadCatalog = () => {};
const mountStrict = eval('"use strict"; (' + %s + ')');
""" % (sel_decl, json.dumps(mount_src))
        got = self.run_js_async(setup, """
await mountStrict({});
return [selAnchor, calls];""")
        self.assertEqual(got, [None, [["render"], ["reload"]]])

    def test_load_view_follow_reloads_once_for_a_persistent_mismatch(self):
        # Round 22: a mismatch the reload does not clear (the server never lists the channel)
        # reloads once per mismatch set, not on every follow.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let reloadCalls = 0;
const api = { lineupView: async () => ({ lineups: [], rows: [], not_sent: {}, extra: [], others: [] }) };
const reload = async () => { reloadCalls++; return true; };   // leaves S.channels untouched
const renderView = () => {};
const toastError = () => {};
let S = { channels: [{ id: 1, enabled: true, name: "Ch1" }], view: null };
globalThis.setTimeout = () => 4242;
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
await loadView(2);
await loadView(2);
await loadView(2);
return reloadCalls;""")
        self.assertEqual(got, 1)

    def test_reload_sequence_and_mount_guards(self):
        # Round 22: an older overlapping reload landing last applies nothing (sequence), and a
        # reload finishing after the page changed applies nothing and reports false (identity).
        setup = """
let reloadSeq = 0;
const calls = [], resolvers = [];
const api = { listChannels: async () => { calls.push(["listChannels"]); return new Promise((r) => resolvers.push(r)); } };
const loadProviders = async () => [], loadLineups = async () => [], loadConfig = async () => null;
const setLineups = () => {}, settleHeld = () => {}, renderFrame = () => {};
const loadView = () => calls.push(["loadView"]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const draft = { loaded: false };
let S = { channels: [{ id: 99 }], view: null };
""" + grab("reload")
        got = self.run_js_async(setup, """
const r1 = reload();
const r2 = reload();
resolvers[1]([{ id: 2 }]);
const ok2 = await r2;
resolvers[0]([{ id: 1 }]);
const ok1 = await r1;
const afterSeq = [S.channels.map((c) => c.id), ok1, ok2];
const r3 = reload();
S = { channels: [{ id: 7 }], view: null };
resolvers[2]([{ id: 3 }]);
const ok3 = await r3;
return [...afterSeq, S.channels.map((c) => c.id), ok3, calls.filter((c) => c[0] === "loadView").length];""")
        # Round 25: superseded/identity-stale reloads now report null, not false.
        self.assertEqual(got, [[2], None, True, [7], None, 1])

    def test_save_first_plans_from_the_fresh_copy_including_its_disabled_extra(self):
        # Round 22: saveFirst plans from the fresh read, so a stream disabled elsewhere since
        # the page loaded rides along in the sent order (planning from the page copy would drop it).
        sel = 'tr[data-id="1"] [data-grid-first=""][data-provider="p1"][data-stream="11"]'
        fresh = channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11"), stream("p1", "12", disabled=True))
        got = self.save_first_run(channel(1, "Raccoon Network HD", stream("p2", "21"), stream("p1", "11")), "p1", {}, sel,
                                  shown="11", fresh=fresh)
        self.assertEqual(got[1], ["streamOrders", [{
            "id": 1,
            "was": [{"provider": "p2", "stream_id": "21"}, {"provider": "p1", "stream_id": "11"},
                    {"provider": "p1", "stream_id": "12", "disabled": True}],
            "streams": [{"provider": "p1", "stream_id": "11"}, {"provider": "p2", "stream_id": "21"},
                        {"provider": "p1", "stream_id": "12", "disabled": True}]}]])

    def test_side_panel_move_refuses_when_the_anchor_copy_flag_changed(self):
        # Round 22: moving B beside the second A, whose disabled flag flipped since the panel
        # opened (op captured beforeDisabled false, stored true): refused, nothing saved.
        stored = [{"provider": "p1", "stream_id": "11", "name": "A"},
                  {"provider": "p1", "stream_id": "11", "name": "A dup", "disabled": True},
                  {"provider": "p1", "stream_id": "12", "name": "B"}]
        got = self.run_js_async(self.panel_setup(stored, 'return { id: 1, streams: body.streams };'), """
await sidePanel(ch0);
opFn({ type: "move", key: "p1:12", occ: 0, wasDisabled: false, baseCount: 1,
       beforeKey: "p1:11", beforeOcc: 1, beforeDisabled: false, beforeCount: 2 });
await new Promise((r) => setTimeout(r, 10));
return calls;""")
        self.assertEqual([c for c in got if c[0] == "update"], [])
        self.assertIn(["toast", "Streams changed elsewhere",
                       "The stream this one was moving beside changed since the panel opened; showing the latest. Please try the edit again.",
                       "warn"], got)

    def test_side_panel_landed_save_does_not_roll_back_queued_edits(self):
        # Round 22: two disables queued at once; when the first lands, the draft (holding the
        # second edit) is not rebuilt/redrawn under it; the last queued op reconciles.
        stored = [{"provider": "p1", "stream_id": "11", "name": "A"},
                  {"provider": "p1", "stream_id": "12", "name": "B"},
                  {"provider": "p1", "stream_id": "13", "name": "C"}]
        gated = ('await new Promise((r) => { (globalThis.__rels = globalThis.__rels || []).push(r); });'
                 ' stored = JSON.parse(JSON.stringify(body.streams)); return { id: 1, streams: body.streams };')
        got = self.run_js_async(self.panel_setup(stored, gated), """
const tick = () => new Promise((r) => setTimeout(r, 10));
await sidePanel(ch0);
opFn({ type: "disable", key: "p1:11", occ: 0, wasDisabled: false, baseCount: 1, disabled: true });
opFn({ type: "disable", key: "p1:12", occ: 0, wasDisabled: false, baseCount: 1, disabled: true });
// Round 23: the real orderList applies each edit to the draft at once; the stub does not, so
// mirror its optimistic edits here: both disables are already visible before any save lands.
draftStreams[0].disabled = true;
draftStreams[1].disabled = true;
await tick(); await tick();
const duringDraws = drawCalls;
globalThis.__rels[0]();
await tick(); await tick();
const during = [drawCalls, draftStreams.map((s) => s.stream_id + ":" + (s.disabled ? "off" : "on"))];
globalThis.__rels[1]();
await tick(); await tick();
return [duringDraws, during, calls.filter((c) => c[0] === "update").length,
  draftStreams.map((s) => s.stream_id + ":" + (s.disabled ? "off" : "on"))];""")
        self.assertEqual(got, [0, [0, ["11:off", "12:off", "13:on"]], 2, ["11:off", "12:off", "13:on"]])

    def test_superseded_view_read_never_replaces_the_newer_view(self):
        # Round 22: two overlapping reads, the older resolving last: its answer is dropped by
        # sequence, so S.view and the render stay with the newer read.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let renders = 0, calls = 0, releaseFirst;
const viewOf = (name) => ({ lineups: [], rows: [{ key: "main:coax-1", lineup: "main", channel: 1, game: false, number: "1", name, station: "", diff: [] }], not_sent: {}, extra: [], others: [] });
const api = { lineupView: async () => { calls++;
  if (calls === 1) return new Promise((r) => { releaseFirst = () => r(viewOf("First")); });
  return viewOf("Second"); } };
const renderView = () => { renders++; };
const toastError = () => {};
let S = { channels: [{ id: 1, name: "Second" }], view: null };
globalThis.setTimeout = () => 4242;
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
const p1 = loadView();
const p2 = loadView();
await p2;
const mid = [S.view.rows[0].name, renders];
releaseFirst();
await p1;
return [...mid, S.view.rows[0].name, renders];""")
        self.assertEqual(got, ["Second", 1, "Second", 1])

    def test_preview_apply_aborts_when_the_page_changes_during_the_fresh_reads(self):
        # Round 22: flipping S while the fresh reads are pending stops Apply before streamOrders.
        ch = channel(1, "Raccoon Network HD", stream("p1", "11"), stream("p2", "21"))
        setup = """
const calls = [];
const handlers = {};
const applyBtn = { disabled: false, onclick: null };
const check = { checked: true };
const toEl = { textContent: "" };
const el = { addEventListener(n, f) { handlers[n] = f; },
             querySelector: (s) => (s === "[data-uf]:checked" ? (check.checked ? check : null)
               : s === '[data-uf="0"]' ? check : toEl) };
let releaseReads;
const gate = new Promise((r) => { releaseReads = r; });
const api = { getChannel: async (id) => { calls.push(["getChannel", id]); await gate;
    return { id, streams: [{provider: "p1", stream_id: "11", name: "Stream 11"},
                           {provider: "p2", stream_id: "21", name: "Stream 21"}] }; },
  streamOrders: async (items) => { calls.push(["streamOrders", items]); return {updated: [1], stale: []}; } };
const busy = async (btn, fn) => { btn.disabled = true; try { return await fn(); } finally { btn.disabled = false; } };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (what, err) => calls.push(["toastError", what, err && err.message]);
const providerName = (provs, id) => ({ p1: "Alpha TV", p2: "Beta IPTV" })[id] || id;
const checkHtml = () => "";
const icon = () => "";
const esc = String;
const openModal = () => ({ el, close() { calls.push(["close"]); } });
const $ = () => applyBtn;
const reload = async () => { calls.push(["reload"]); return true; };
const autoMatch = () => {};
let S = { view: { matches: {} }, providers: [], channels: [] };
""" + grab("useFirstPreview")
        got = self.run_js_async(setup, """
useFirstPreview("p2", %s);
const done = applyBtn.onclick({ currentTarget: applyBtn });
await new Promise((r) => setTimeout(r, 10));
S = {};   // left (and returned) while the fresh reads are pending
releaseReads();
await done;
await new Promise((r) => setTimeout(r, 10));
return calls;""" % json.dumps([ch]))
        self.assertEqual(got, [["getChannel", 1]])

    def test_number_box_save_and_failure_paths(self):
        # Round 22: a saved number updates the box and its reset target; a failed save resets to
        # the last saved (row) number, not the channel's older stored one; garbage never saves.
        setup = """
const calls = [];
const ch = { id: 1, number: "40", streams: [] };
const chById = (id) => ch;
const rows = [{ dataset: { id: "1" } }];
const api = { updateChannel: async (id, body) => { calls.push([id, body]);
  if (body.number === "99") throw new Error("boom"); return { number: body.number }; } };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (what, err) => calls.push(["toastError", what, err && err.message]);
const loadView = () => calls.push(["loadView"]);
let S = { channels: [ch] };
""" + grab("onChange")
        got = self.run_js_async(setup, """
const t = { matches: (s) => s === "[data-num]", value: "99", defaultValue: "77", closest: () => rows[0] };
await onChange({ target: t });
const failedFirst = [t.value, t.defaultValue, ch.number];   // back to the displayed 77, stored still 40
t.value = "42";
await onChange({ target: t });
const saved = [t.value, t.defaultValue, ch.number];
t.value = "abc";
await onChange({ target: t });
return [calls, failedFirst, saved, t.value];""")
        self.assertEqual(got, [
            [[1, {"number": "99"}], ["toastError", "Could not save number", "boom"],
             [1, {"number": "42"}], ["loadView"],
             ["toast", "Invalid number", "Use a number like 101 or 101.1", "warn"]],
            ["77", "77", "40"], ["42", "42", "42"], "42"])

    def test_number_save_merges_into_the_current_record_after_a_follow_replaced_it(self):
        # Round 28: a follow replaces S.channels while the number save is in flight; the
        # confirmed number lands on the replacement record, not the captured object.
        setup = """
const orig = { id: 1, number: "40", streams: [] };
let repl = null;
const chById = (id) => S.channels.find((c) => c.id === id);
const rows = [{ dataset: { id: "1" } }];
const api = { updateChannel: async (id, body) => { repl = { id: 1, number: "40", streams: [] };
  S.channels = [repl]; return { number: body.number }; } };
const toast = () => {}, toastError = () => {};
const loadView = () => {};
let S = { channels: [orig] };
""" + grab("onChange")
        got = self.run_js_async(setup, """
const t = { matches: (s) => s === "[data-num]", value: "42", defaultValue: "40", closest: () => rows[0] };
await onChange({ target: t });
return [orig.number, repl.number, t.value];""")
        self.assertEqual(got, ["40", "42", "42"])

    def test_rejected_number_save_restores_the_repainted_row(self):
        # Round 42: a lineup refresh repainting the row during the save copies the typed
        # value into the replacement input; the refusal restores that visible input to its
        # confirmed value, without overwriting a newer edit made meanwhile.
        setup = """
const visible = { value: "99", defaultValue: "77" };
document.querySelector = () => visible;
const ch = { id: 1, number: "40", streams: [] };
const chById = () => ch;
const api = { updateChannel: async () => { throw new Error("boom"); } };
const toastError = () => {};
const loadView = () => {};
let S = { channels: [ch] };
""" + grab("onChange")
        got = self.run_js_async(setup, """
const t = { matches: (s) => s === "[data-num]", value: "99", defaultValue: "77",
            closest: () => ({ dataset: { key: "main:coax-1" } }) };
await onChange({ target: t });
const restored = visible.value;
visible.value = "55";   // a newer edit in the replacement row
await onChange({ target: t });
return [restored, visible.value];""")
        self.assertEqual(got, ["77", "55"])

    def test_streams_cell_names_the_effective_first_stream(self):
        # Round 47: the name under the pills is the stream pillsHtml marks first (provider
        # type, then saved order), not the first saved playable stream.
        setup = """
let S = { providers: [{ id: "p1", name: "Alpha TV", type: "xtream" }, { id: "p9", name: "FastCo", type: "fastchannels" }] };
const esc = String;
const pendHtml = () => "";
""" + grab("streamsCell")
        ch = channel(7, "Raccoon Network HD", stream("p1", "72"), stream("p9", "71"))
        got = self.run_js(setup, "return streamsCell(%s, null);" % json.dumps(ch))
        name_part = got.split("first-name")[1] if "first-name" in got else ""
        self.assertIn("Stream 71", name_part)
        self.assertNotIn("Stream 72", name_part)

    def test_ch_by_id_is_safe_after_unmount(self):
        # Round 47: a save completing after the page closed (S null) must not throw and be
        # reported as a failure: chById reads nothing and callers fall back to their record.
        setup = """
let S = null;
""" + grab("const chById")
        got = self.run_js(setup, "return chById(1) === undefined;")
        self.assertEqual(got, True)

    def test_select_all_catalog_restores_focus_to_the_new_button(self):
        # Round 44: after the redraw replaces the busy-disabled button, focus goes to the new
        # Select all (data-act="cat-select-all") so Escape still reaches the panel.
        setup = """
const calls = [];
const btn = { focused: 0, focus() { this.focused++; } };
const catQ = { focused: 0, focus() { this.focused++; } };
document.querySelector = () => catQ;   // the pending-action focus parking spot
const root = { querySelector: (sel) => { calls.push(sel); return sel.includes("cat-select-all") ? btn : null; } };
let S = { cat: { provider: "p1", group: "News", q: "", total: 1, selected: new Map() } };
const api = { streams: async () => ({ items: [{ provider: "p1", stream_id: "5" }], total: 1 }) };
const normalizePage = (r) => r;
const refKey = (s) => `${s.provider}|${s.stream_id}`;
const renderCatalogList = () => {};
const toastError = (what, err) => calls.push(["toastError", what, String(err && err.message || err)]);
""" + grab("selectAllCatalog")
        got = self.run_js_async(setup, """
await selectAllCatalog();
return [calls, btn.focused, S.cat.selected.size, catQ.focused];""")
        self.assertEqual(got, [['[data-act="cat-select-all"]'], 1, 1, 1])

    def test_live_backups_count_distinct_playable_feeds(self):
        # Rounds 30-31: a duplicated copy of the playing stream is no failover backup.
        # (liveBackups lives in lineupview.js, which this harness loads whole.)
        setup = ""
        got = self.run_js(setup, """
const s = (id) => ({ provider: "p1", stream_id: id });
return [
  liveBackups({ streams: [s("11"), s("11")] }).map((x) => x.stream_id),
  liveBackups({ streams: [s("11"), s("11"), s("21")] }).map((x) => x.stream_id),
  liveBackups({ streams: [s("11"), s("21")] }).map((x) => x.stream_id),
];""")
        self.assertEqual(got, [[], ["21"], ["21"]])

    def test_play_first_button_only_for_playable_streams(self):
        # Round 22: in the order list, Play first is offered only for streams that can play
        # (not provider_off, not fc_state-blocked), at their row indexes.
        setup = self.ORDERLIST_DOM + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const streams = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p1", stream_id: "12", name: "B", provider_off: true },
  { provider: "p1", stream_id: "13", name: "C", fc_state: "inactive" },
  { provider: "p1", stream_id: "14", name: "D" },
];
orderList(el, streams, { first: true, onOp: () => {} });
return [...bList.innerHTML.matchAll(/data-bfirst="([0-9]+)"/g)].map((m) => m[1]);""")
        self.assertEqual(got, ["3"])

    def test_drag_release_outside_and_lost_capture_cancel_the_gesture(self):
        # Round 22: a pointermove with no buttons held (released off-list) cancels and restores;
        # lostpointercapture does the same; neither emits a move.
        setup = self.ORDERLIST_DOM + grab("const streamTag") + grab("orderList")
        got = self.run_js(setup, """
const onOp = (op) => ops.push(op);
const streams = [
  { provider: "p1", stream_id: "11", name: "A" },
  { provider: "p1", stream_id: "12", name: "B" },
  { provider: "p1", stream_id: "13", name: "C" },
];
const draw = orderList(el, streams, { onOp });
const down = (i) => listHandlers.pointerdown({ target: { closest: (s) => (s === ".backup-item" ? { dataset: { i: String(i) } } : null) },
  button: 0, clientY: 42, pointerId: 1 });
down(2);
listHandlers.pointermove({ pointerId: 1, clientY: 15, buttons: 1, preventDefault() {} });   // C before B
const movedDraft = streams.map((s) => s.name);   // Round 23: the held-button move really moved it
listHandlers.pointermove({ pointerId: 1, clientY: 15, buttons: 0, preventDefault() {} });   // released outside
listHandlers.pointerup({ pointerId: 1 });
const afterRelease = [streams.map((s) => s.name), ops.length];
streams.splice(0, streams.length,
  { provider: "p1", stream_id: "11", name: "A" }, { provider: "p1", stream_id: "12", name: "B" },
  { provider: "p1", stream_id: "13", name: "C" });
draw();
down(2);
listHandlers.pointermove({ pointerId: 1, clientY: 15, buttons: 1, preventDefault() {} });
const movedDraft2 = streams.map((s) => s.name);
listHandlers.lostpointercapture({ pointerId: 1 });
listHandlers.pointerup({ pointerId: 1 });
return [movedDraft, afterRelease, movedDraft2, streams.map((s) => s.name), ops, typeof draw.cancelDrag];""")
        self.assertEqual(got, [["A", "C", "B"], [["A", "B", "C"], 0], ["A", "C", "B"], ["A", "B", "C"], [], "function"])

    def test_follow_timers_do_nothing_after_the_page_state_is_replaced(self):
        # Round 22: the 6 s recheck timer, the 300 s follow timer and the visibility listener
        # all check identity (S === st), not mere non-null: replacing S before they fire makes
        # each a no-op.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let viewCalls = 0;
const api = { lineupView: async () => { viewCalls++; return { lineups: [], rows: [], not_sent: {}, extra: [], others: [] }; } };
const renderView = () => {};
const toastError = () => {};
const origS = { view: null, channels: [] };
let S = origS;
const realSetTimeout = globalThis.setTimeout;
const timers = [], listeners = [];
document.hidden = false;
document.addEventListener = (t, f) => { if (!listeners.includes(f)) listeners.push(f); };
document.removeEventListener = (t, f) => { const i = listeners.indexOf(f); if (i >= 0) listeners.splice(i, 1); };
globalThis.setTimeout = (fn, ms) => { timers.push([fn, ms]); return timers.length; };
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
await loadView();                    // arms the 6 s recheck
S = {};
timers[timers.length - 1][0]();      // stale recheck: no read
const afterRecheck = viewCalls;
S = origS;
armViewFollow(S);
document.hidden = true;
timers[timers.length - 1][0]();      // hidden: registers the visibility listener
S = {};
document.hidden = false;
[...listeners].forEach((f) => f());  // stale listener: no read
const afterListener = viewCalls;
// Round 23: the visible slow-timer path checks identity too, not only the hidden branch.
S = origS;
armViewFollow(S);
const slowFire = timers[timers.length - 1][0];
S = {};
slowFire();
return [afterRecheck, afterListener, viewCalls];""")
        self.assertEqual(got, [1, 1, 1])

    def test_frame_focus_signature_names_the_selection_bar_and_row_key(self):
        # Round 22: the selection bar scopes its Auto-match away from the page head's, and a
        # twin row is named by its data-key, not its channel id.
        setup = """
const el = (attrs = {}, o = {}) => ({ id: o.id || "", tagName: o.tagName || "BUTTON",
  value: o.value || "", defaultValue: o.defaultValue || "", selectionStart: o.start ?? null, selectionEnd: o.end ?? null,
  hasAttribute: (n) => n in attrs, getAttribute: (n) => attrs[n] ?? null,
  closest: (s) => (o.closest || {})[s] || null });
const inSelBar = { ".selection-bar": {} };
const rowKey = { "tr[data-id]": { dataset: { key: "main:coax-5", id: "5" } } };
""" + grab("frameFocusSig") + grab("sigFor")
        got = self.run_js(setup, """
return [
  frameFocusSig(el({ "data-act": "automatch" }, { closest: inSelBar })).sel,
  frameFocusSig(el({ "data-sel": "" }, { closest: rowKey })).sel,
];""")
        self.assertEqual(got, ['.selection-bar [data-act="automatch"]', 'tr[data-key="main:coax-5"] [data-sel=""]'])


    def test_follow_unchecked_view_rearms_one_recheck_then_follows(self):
        # Rounds 22-27: a follow read that comes back unchecked (DVR read failed server-side)
        # while the page held a checked view keeps the last check's diffs over this response's
        # current Coax rows, labeled historical (the header offers no Sync while it stands),
        # arms exactly one 6 s recheck, and a still-unchecked retry falls back to the 300 s
        # follow on the same terms; a checked follow then replaces it and Sync returns.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let viewCalls = 0;
const rowNow = { key: "main:coax-1", lineup: "main", channel: 1, game: false, number: "40", name: "Current", station: "", diff: [] };
let view = { checked: false, error: "x", checked_at: 0,
             lineups: [{id: "main", name: "Main", added: true, number_note: ""}],
             rows: [rowNow], not_sent: {}, extra: [], others: [] };
const api = { lineupView: async () => { viewCalls++; return view; } };
let renders = 0;
const renderView = () => { renders++; };
const toastError = () => {};
const esc = String, fmtInt = String, fmtAgo = () => "just now", icon = () => "";
let S = { channels: [{ id: 1, enabled: true, name: "Current" }], tab: "dvr", lineup: "",
          view: { checked: true, checked_at: 12345, error: "",
                  lineups: [{id: "main", name: "Main", added: true, number_note: ""}],
                  rows: [{...rowNow, name: "Good", diff: ["number"]}], not_sent: {}, extra: [],
                  others: [{source: "Antenna", number: "4.1", name: "WXYZ", station: ""}] } };
const realSetTimeout = globalThis.setTimeout;
const timers = [];
globalThis.setTimeout = (fn, ms) => { timers.push([fn, ms]); return timers.length; };
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("viewHeadHtml") + grab("loadView")
        got = self.run_js_async(setup, """
const tick = () => new Promise((r) => realSetTimeout(r, 10));
const snap = () => [S.view.rows[0].name, S.view.rows[0].diff.join(","), S.view.stale === true,
                    S.view.others.length, S.view.checked_at, viewHeadHtml().includes('data-act="dvr-sync"')];
await loadView(2);
const first = [viewCalls, timers[timers.length - 1][1], ...snap()];
timers[timers.length - 1][0]();
await tick();
const second = [viewCalls, timers[timers.length - 1][1], ...snap()];
view = {...view, checked: true, error: "", rows: [{...rowNow, diff: ["number"]}], others: []};
timers[timers.length - 1][0]();
await tick();
return [...first, ...second, viewCalls, S.view.rows[0].name, renders, S.view.stale === true,
        viewHeadHtml().includes('data-act="dvr-sync"')];""")
        # Each unchecked read repaints at once over the current rows (Sync hidden, diff kept);
        # the checked read restores Sync.
        # Round 28: the preserved comparison keeps the last successful check's timestamp (12345),
        # not the unchecked response's 0.
        self.assertEqual(got, [1, 6000, "Current", "number", True, 1, 12345, False,
                               2, 300000, "Current", "number", True, 1, 12345, False,
                               3, "Current", 3, False, True])


    def test_load_view_recheck_chain_continues_while_differences_remain_then_follows(self):
        # Round 23: from depth 2 the 6 s recheck chain continues while the view still shows
        # push-resolvable differences, stops at the depth-10 cap into the 300 s follow, and a
        # cleared diff stops it into the follow at once. Retired/switched-off extras (which Sync
        # can never clear) do not keep the chain going.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let viewCalls = 0;
const rowDiff = { key: "main:coax-1", lineup: "main", channel: 1, game: false, number: "40", name: "Ch1", station: "", diff: ["number"] };
const rowClean = {...rowDiff, diff: []};
let view = { checked: true, error: "", lineups: [{id: "main", name: "Main", added: true, number_note: ""}],
             rows: [rowDiff], not_sent: {}, extra: [], others: [] };
const api = { lineupView: async () => { viewCalls++; return view; } };
const renderView = () => {};
const toastError = () => {};
let S = { channels: [{ id: 1, enabled: true, name: "Ch1" }], view: null };
const realSetTimeout = globalThis.setTimeout;
const timers = [];
globalThis.setTimeout = (fn, ms) => { timers.push([fn, ms]); return timers.length; };
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
const tick = () => new Promise((r) => realSetTimeout(r, 10));
const fire = async () => { timers[timers.length - 1][0](); await tick(); };
await loadView(2);
const seen = [[viewCalls, timers[timers.length - 1][1]]];
for (let i = 0; i < 8; i++) { await fire(); seen.push([viewCalls, timers[timers.length - 1][1]]); }
view = {...view, rows: [rowClean]};
await fire();
seen.push([viewCalls, timers[timers.length - 1][1]]);
return seen;""")
        self.assertEqual(got, [[1, 6000], [2, 6000], [3, 6000], [4, 6000], [5, 6000],
                               [6, 6000], [7, 6000], [8, 6000], [9, 300000], [10, 300000]])

    def test_follow_refreshes_channel_records_after_applying_its_view(self):
        # Round 23: the slow follow (only it, not the 6 s rechecks) refreshes S.channels after
        # applying its view, so stream-order/playability changes elsewhere show without any
        # id, enabled or name changing.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let listCalls = 0, renders = 0;
const api = {
  lineupView: async () => ({ lineups: [{id: "main", name: "Main", added: true, number_note: ""}],
    rows: [{ key: "main:coax-1", lineup: "main", channel: 1, game: false, number: "40", name: "Ch1", station: "", diff: [] }],
    not_sent: {}, extra: [], others: [] }),
  listChannels: async () => { listCalls++; return [{ id: 1, enabled: true, name: "Ch1",
    streams: [{provider: "p2", stream_id: "21"}, {provider: "p1", stream_id: "11"}] }]; },
};
const renderView = () => { renders++; };
const toastError = () => {};
let settled = 0, barRefreshes = 0;
const draft = { loaded: true };
const settleHeld = () => { settled++; };
const refreshPendingBar = () => { barRefreshes++; };
let S = { channels: [{ id: 1, enabled: true, name: "Ch1",
  streams: [{provider: "p1", stream_id: "11"}, {provider: "p2", stream_id: "21"}] }], view: null };
globalThis.setTimeout = () => 4242;
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
await loadView(2);
const plain = [listCalls, S.channels[0].streams[0].provider];
await loadView(2, false, true);
return [...plain, listCalls, S.channels[0].streams[0].provider, renders, settled, barRefreshes];""")
        # Rounds 26-27: the follow's record refresh also settles held suggestions, as reload()
        # does, and refreshes the pending bar (and with it the held draft) afterwards.
        self.assertEqual(got, [0, "p1", 1, "p2", 3, 1, 1])

    def test_follow_unchecked_refreshes_records_and_providers(self):
        # Round 29: a slow follow that comes back unchecked (DVR offline) still refreshes the
        # Coax channel records and providers, so stream order and provider_off stay current
        # while the comparison is historical.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let listCalls = 0, provCalls = 0, settled = 0, barRefreshes = 0;
const rowNow = { key: "main:coax-1", lineup: "main", channel: 1, game: false, number: "40", name: "Ch1", station: "", diff: [] };
const api = {
  lineupView: async () => ({ checked: false, error: "x", checked_at: 0,
    lineups: [{id: "main", name: "Main", added: true, number_note: ""}],
    rows: [rowNow], not_sent: {}, extra: [], others: [] }),
  listChannels: async () => { listCalls++; return [{ id: 1, enabled: true, name: "Ch1",
    streams: [{provider: "p2", stream_id: "21"}, {provider: "p1", stream_id: "11"}] }]; },
};
const loadProviders = async () => { provCalls++; return [{ id: "p9", enabled: true }]; };
const loadLineups = async () => [{ id: "main", name: "Main", channels: [1], enabled: true },
                                 { id: "kids", name: "Kids", channels: [], enabled: true }];
const setLineups = (ls) => { S.lineups = ls.filter((l) => l.enabled !== false);
  S.offLineups = new Set(ls.filter((l) => l.enabled === false).map((l) => l.id));
  S.lineupNames = Object.fromEntries(ls.map((l) => [l.id, l.name || l.id])); };
const renderView = () => {};
const toastError = () => {};
const draft = { loaded: true };
const settleHeld = () => { settled++; };
const refreshPendingBar = () => { barRefreshes++; };
let S = { channels: [{ id: 1, enabled: true, name: "Ch1",
    streams: [{provider: "p1", stream_id: "11"}, {provider: "p2", stream_id: "21"}] }],
  providers: [{ id: "p1", enabled: true }],
  lineups: [{ id: "main", name: "Main", channels: [1], enabled: true }], offLineups: new Set(), lineupNames: {},
  view: { checked: true, checked_at: 5, error: "",
          lineups: [{id: "main", name: "Main", added: true, number_note: ""}],
          rows: [{...rowNow, diff: ["number"]}], not_sent: {}, extra: [], others: [] } };
globalThis.setTimeout = () => 4242;
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
await loadView(2, false, true);
return [listCalls, S.channels[0].streams[0].provider, S.providers[0].id, provCalls,
        settled, barRefreshes, S.view.stale === true, S.view.rows[0].diff.join(","),
        S.lineups.map((l) => l.id).join(",")];""")
        # Round 32: lineup records refresh with the follow too (a new empty lineup is selectable).
        self.assertEqual(got, [1, "p2", "p9", 1, 1, 1, True, "number", "main,kids"])

    def test_follow_dvr_off_clears_the_comparison(self):
        # Round 32: integration switched off (dvr_off) clears the historical comparison instead
        # of preserving it as stale; a temporary failure on the same DVR keeps it (round 29).
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let listCalls = 0;
const rowNow = { key: "main:coax-1", lineup: "main", channel: 1, game: false, number: "40", name: "Current", station: "", diff: [] };
const api = {
  lineupView: async () => ({ checked: false, dvr_off: true, error: "", checked_at: 0,
    lineups: [{id: "main", name: "Main", added: false, number_note: ""}],
    rows: [rowNow], not_sent: {}, extra: [], others: [] }),   // server builds it with no DVR devices: no tuners
  listChannels: async () => { listCalls++; return [{ id: 1, enabled: true, name: "Current", streams: [] }]; },
};
const renderView = () => {};
const toastError = () => {};
const draft = { loaded: false };
const settleHeld = () => {}, refreshPendingBar = () => {};
let S = { channels: [{ id: 1, enabled: true, name: "Current", streams: [] }], view: null,
          tab: "dvr", lineup: "" };
S.view = { checked: true, checked_at: 42, error: "", stale: true,
           lineups: [{id: "main", name: "Main", added: true, number_note: ""}],
           rows: [{...rowNow, name: "Good", diff: ["number"]}], not_sent: {}, extra: [],
           others: [{source: "Antenna", number: "4.1", name: "WXYZ", station: ""}] };
globalThis.setTimeout = () => 4242;
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
await loadView(2, false, true);
return [S.view.checked, S.view.stale === true, S.view.rows[0].name, S.view.others.length, listCalls];""")
        # The previously displayed Antenna tuner is cleared, not retained, when the DVR is off.
        self.assertEqual(got, [False, False, "Current", 0, 1])

    def test_failed_follow_still_refreshes_records(self):
        # Round 32: the lineup request itself failed (not merely unchecked): the independent
        # record refresh still runs on a follow, keeping Coax rows current.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let listCalls = 0;
const api = {
  lineupView: async () => { throw new Error("boom"); },
  listChannels: async () => { listCalls++; return [{ id: 1, enabled: true, name: "Ch1",
    streams: [{provider: "p2", stream_id: "21"}] }]; },
};
const renderView = () => {};
const toastError = () => {};
const draft = { loaded: false };
const settleHeld = () => {}, refreshPendingBar = () => {};
let S = { channels: [{ id: 1, enabled: true, name: "Ch1", streams: [{provider: "p1", stream_id: "11"}] }],
          view: { checked: true, checked_at: 7, error: "", rows: [{ name: "Good" }], not_sent: {}, extra: [], others: [] } };
globalThis.setTimeout = () => 4242;
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
await loadView(2, false, true);
return [listCalls, S.channels[0].streams[0].provider, S.view.stale === true];""")
        self.assertEqual(got, [1, "p2", True])

    def test_refresh_pending_bar_removes_an_empty_bar_and_saves_the_draft(self):
        # Round 27: once the last held suggestion settles, the bar is removed (not repainted as
        # "Save 0 checked") and the draft save runs either way.
        setup = """
let saves = 0;
const bar = { removed: false, html: "",
              set outerHTML(v) { this.html = v; }, get outerHTML() { return this.html; },
              remove() { this.removed = true; } };
const $ = (sel) => sel === ".pending-bar" ? bar : null;
const root = {};
const pendingBar = () => "BAR";
const countersHtml = () => "", counters = () => ({});
const saveDraft = () => { saves++; };
let S = { pending: new Map() };
""" + grab("refreshPendingBar")
        got = self.run_js(setup, """
refreshPendingBar();
const first = [bar.removed, bar.html, saves];
S.pending.set(1, {});
refreshPendingBar();
return [first, [bar.removed, bar.html, saves]];""")
        self.assertEqual(got, [[True, "", 1], [True, "BAR", 2]])

    def test_preview_apply_submits_nothing_after_cancel_during_the_reads(self):
        # Round 23: Cancel during the fresh reads closes the modal; Apply then submits nothing
        # (no streamOrders, no toast, no reload) even though the reads succeed.
        ch = channel(1, "Raccoon Network HD", stream("p1", "11"), stream("p2", "21"))
        setup = """
const calls = [];
const handlers = {};
const applyBtn = { disabled: false, onclick: null };
const check = { checked: true };
const toEl = { textContent: "" };
const el = { addEventListener(n, f) { handlers[n] = f; },
             querySelector: (s) => (s === "[data-uf]:checked" ? (check.checked ? check : null)
               : s === '[data-uf="0"]' ? check : toEl) };
let releaseReads;
const gate = new Promise((r) => { releaseReads = r; });
const api = { getChannel: async (id) => { calls.push(["getChannel", id]); await gate;
    return { id, streams: [{provider: "p1", stream_id: "11", name: "Stream 11"},
                           {provider: "p2", stream_id: "21", name: "Stream 21"}] }; },
  streamOrders: async (items) => { calls.push(["streamOrders", items]); return {updated: [1], stale: []}; } };
const busy = async (btn, fn) => { btn.disabled = true; try { return await fn(); } finally { btn.disabled = false; } };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (what, err) => calls.push(["toastError", what, err && err.message]);
const providerName = (provs, id) => ({ p1: "Alpha TV", p2: "Beta IPTV" })[id] || id;
const checkHtml = () => "";
const icon = () => "";
const esc = String;
let modal = null;
const openModal = () => { modal = { el, closed: false, close() { this.closed = true; calls.push(["close"]); } }; return modal; };
const $ = () => applyBtn;
const reload = async () => { calls.push(["reload"]); return true; };
const autoMatch = () => {};
let S = { view: { matches: {} }, providers: [], channels: [] };
""" + grab("useFirstPreview")
        got = self.run_js_async(setup, """
useFirstPreview("p2", %s);
const done = applyBtn.onclick({ currentTarget: applyBtn });
await new Promise((r) => setTimeout(r, 10));
modal.close();   // Cancel while the reads are pending
releaseReads();
await done;
await new Promise((r) => setTimeout(r, 10));
return calls;""" % json.dumps([ch]))
        self.assertEqual(got, [["getChannel", 1], ["close"]])


    def save_checked_setup(self):
        return (grab("const jsonOf") + grab("const pendingJson") + grab("const draftKey")
                + grab("saveChecked") + """
function saveDraft() {
  draft.loaded = true;
  draft.sent = draftKey(pendingJson(), draft.job);
}
""")

    def test_failed_draft_keeps_checks_until_save_retries(self):
        setup = (plain(read("autosave.js")) + grab("const jsonOf") + grab("const pendingJson")
                 + grab("const draftKey") + grab("const refKey") + grab("saveDraft") + grab("saveChecked") + """
const S = {pending:new Map([[1, {backups:[{provider:"p", stream_id:"1", checked:true, sure:false}]}]])};
const draft = newDraft({loaded:true, rev:4});
const toast = () => {}, toastError = () => {}, setTimeout = () => {}, chById = id => ({id});
let fail = true, loads = 0;
const applied = [];
const api = {
  saveSuggestions: async ({rev}) => {
    if (fail) throw {status:500};
    return {rev:rev + 1};
  },
  applyChannels: async (items, rev) => applied.push([items, rev])
};
const reload = async () => {
  loads++;
  if (duringReload && loads === 1) {
    S.pending.get(1).backups[0].checked = true;
    saveDraft();
  }
  return true;
};
""")
        for during_reload in (False, True):
            got = self.run_js_async(setup + "const duringReload = " + json.dumps(during_reload) + ";", """
if (duringReload) {
  S.pending.get(1).backups[0].checked = false;
  draft.sent = draftKey(pendingJson(), draft.job);
}
await saveChecked();
const before = [applied.length, S.pending.get(1).backups[0].checked, loads];
fail = false;
await saveChecked();
return [before, applied, S.pending.size, loads];""")
            items = [{"id": 1, "add_streams": [{"provider": "p", "stream_id": "1"}]}]
            self.assertEqual(got, [[0, True, int(during_reload)], [[items, 5]], 0, 2 + int(during_reload)])

    def test_save_waits_for_settled_revision_and_stops_on_conflict(self):
        setup = """
const chById = id => ({id});
const calls = [], toast = (title, body) => calls.push([title, body]);
const renderFrame = () => calls.push("render");
const S = {pending: new Map([1,2,3].map(id => [id, {backups: [{provider:"p", stream_id:id, checked:true}]}]))};
let draft = {rev:4}, loads = 0;
const reload = async () => {
  if (!loads++) {
    draft.busy = true;
    draft.writing = new Promise(resolve => setTimeout(() => {
      draft.rev = 5; draft.busy = false; resolve();
    }, 1));
  }
  return true;
};
const loadDraft = async () => {
  draft = {rev:6};
  S.pending.get(1).backups[0].checked = false;
};
const api = {applyChannels: async (items, rev) => {
  calls.push([items.length, rev]);
  if (items.length > 1 && batchStatus === 500) throw {status:500};
  throw {status:409, message: items.length > 1 ? "Channels changed." : "Backup suggestions changed."};
}};
""" + self.save_checked_setup()
        for status in (409, 500):
            got = self.run_js_async(setup + f"const batchStatus = {status};", """
await saveChecked();
return [calls, loads, draft.rev, [...S.pending.values()].map(p => p.backups[0].checked)];""")
            calls = [[3, 5]] if status == 409 else [[3, 5], [1, 5]]
            reason = "Channels changed." if status == 409 else "Backup suggestions changed."
            self.assertEqual(got, [calls + [["Save stopped", reason], "render"], 2, 6, [False, True, True]])

    def test_save_reports_partial_results_before_reloading_on_conflict(self):
        setup = """
const chById = id => ({id, name:"Channel " + id});
const calls = [], toast = (title, body) => calls.push([title, body]);
const renderFrame = () => {}, draft = {rev:5};
const S = {pending: new Map([1,2,3,4].map(id => [id, {backups: [{provider:"p", stream_id:id, checked:true}]}]))};
const reload = async () => { calls.push("reload"); return true; };
const loadDraft = async () => calls.push("draft");
const api = {applyChannels: async items => {
  calls.push(items.map(x => x.id));
  if (items.length > 1) throw {status:500};
  if (items[0].id === 2) throw {status:400, message:"Invalid guide."};
  if (items[0].id === 3) throw {status:409, message:"Channels changed."};
}};
""" + self.save_checked_setup()
        got = self.run_js_async(setup, "await saveChecked(); return calls;")
        self.assertEqual(got, ["reload", [1, 2, 3, 4], [1], [2], [3],
                               ["1 saved, 1 failed, 2 remaining", "Channels changed. Saved: Channel 1. "
                                "Failed: Channel 2 (Invalid guide.). Remaining: Channel 3, Channel 4."],
                               "reload", "draft"])

    def test_offline_restore_waits_for_unchecked_server_copy(self):
        setup = (plain(read("autosave.js")) + grab("const jsonOf") + grab("const pendingJson")
                 + grab("const draftKey") + grab("const refKey") + grab("saveDraft")
                 + grab("loadDraft") + grab("offerUnsaved") + """
const ref = {provider:"p", stream_id:"1"};
const original = JSON.stringify({entries:[{id:1, add_streams:[ref]}]});
let stored = original, draft = newDraft(), S = {channelsLoaded:true};
const localStorage = {getItem:()=>stored, setItem:(_,v)=>stored=v, removeItem:()=>stored=null};
const confirmDialog = async () => true, toast = () => {}, toastError = () => {}, setTimeout = () => {};
const reload = async () => true, settleHeld = () => {}, chById = id => ({id});
const showReview = () => {}, renderFrame = () => saveDraft(), watchAutoMatch = () => {};
let finish;
const writes = [];
const api = {
  applyChannels: async () => { throw {status:409}; },
  suggestions: async () => ({rev:3, pending:{1:{backups:[{...ref, checked:true}]}}}),
  saveSuggestions: ({rev, pending}) => new Promise((resolve, reject) => {
    writes.push([rev, pending[1].backups[0].checked]);
    finish = status => status ? reject({status}) : resolve({rev:4});
  })
};
""")
        got = self.run_js_async(setup, """
const results = [];
for (const mode of [500, 409, "leave", "replace", 0]) {
  stored = original;
  const restoring = offerUnsaved();
  await new Promise(resolve => setImmediate(resolve));
  const waiting = stored === original;
  if (mode === "leave") S = {...S};
  if (mode === "replace") draft = newDraft();
  finish(typeof mode === "number" ? mode : 0);
  await restoring;
  results.push([waiting, stored === original, stored === null]);
}
return [writes, results];""")
        self.assertEqual(got, [[[3, False]] * 5, [[True, True, False]] * 4 + [[True, False, True]]])

    def test_offline_conflict_needs_manual_selection_at_current_revision(self):
        setup = """
const ref = {provider:"p", stream_id:"1"};
let stored = JSON.stringify({entries:[{id:1, add_streams:[ref]}]});
const localStorage = {getItem:()=>stored, removeItem:()=>stored=null};
const calls = [], confirmDialog = async () => true, toast = () => {};
const showReview = () => calls.push("review"), renderFrame = () => {};
const S = {pending:new Map()}, reload = async () => true;
const chById = id => ({id});
let draft = {rev:1};
const loadDraft = async () => {
  draft = {rev:2};
  S.pending.set(1, {backups:[{...ref, checked:true, sure:false}]});
};
const api = {applyChannels: async (items, rev) => {
  calls.push([items, rev]);
  if (!rev) throw {status:409};
}};
""" + grab("const refKey") + grab("offerUnsaved") + self.save_checked_setup()
        got = self.run_js_async(setup, """
await offerUnsaved();
const item = S.pending.get(1).backups[0];
const checked = item.checked;
await saveChecked();
const count = calls.length;
item.checked = true;
await saveChecked();
return [stored, checked, count, calls, S.pending.size];""")
        items = [{"id": 1, "add_streams": [{"provider": "p", "stream_id": "1"}]}]
        self.assertEqual(got, [None, False, 2, [[items, None], "review", [items, 2]], 0])

    def test_save_checked_retries_once_when_a_background_reload_wins(self):
        # Round 24/25: a reload superseded by a newer background reload returns null (not false)
        # without failing; saveChecked runs it once more instead of silently canceling. A plain
        # failure (false, sequence advanced by its own call as the real reload does) is not retried.
        setup = """
const draft = {};
let reloadSeq = 0, reloadCalls = 0, mode = "supersede";
const reload = async () => { reloadCalls++; reloadSeq++;
  if (mode === "supersede" && reloadCalls === 1) return null;
  if (mode === "fail") return false;
  return true; };
const api = { applyChannels: async () => {} };
const chById = () => null;
let S = { pending: new Map() };
""" + self.save_checked_setup()
        got = self.run_js_async(setup, """
await saveChecked();
const first = reloadCalls;
mode = "fail"; reloadCalls = 0;
await saveChecked();
return [first, reloadCalls];""")
        self.assertEqual(got, [2, 1])

    def test_set_channel_enabled_merges_only_the_enabled_value(self):
        # Round 24: a delayed toggle response carrying a full older channel object must not
        # restore the old guide over a guide saved meanwhile; only enabled merges.
        setup = """
let S = {channels: [{id: 1, enabled: true, guide: {station_id: "new"}}]};
const chById = (id) => S.channels.find((c) => c.id === id);
const enabledToggles = new Map();
const calls = [];
const resolvers = [];
const api = {updateChannel: (id, body) => { calls.push(body.enabled); return new Promise((res, rej) => resolvers.push({res, rej})); }};
""" + grab("setChannelEnabled")
        got = self.run_js_async(setup, """
const p = setChannelEnabled(1, false);
resolvers[0].res({id: 1, enabled: false, guide: {station_id: "old"}});
await p;
return [S.channels[0].enabled, S.channels[0].guide.station_id];""")
        self.assertEqual(got, [False, "new"])

    def test_toggle_response_does_not_merge_into_a_later_visit(self):
        # Round 32: the toggle's response arrives after a new visit loaded: it must not merge
        # into the new visit's record; the new visit refreshes instead.
        setup = """
let S = {channels: [{id: 1, enabled: true, guide: {station_id: "old"}}]};
const chById = (id) => S?.channels.find((c) => c.id === id);
const enabledToggles = new Map();
const calls = [];
const resolvers = [];
const loadView = () => calls.push(["loadView"]);
const reload = async () => calls.push(["reload"]);
const api = {updateChannel: (id, body) => { calls.push(body.enabled); return new Promise((res, rej) => resolvers.push({res, rej})); }};
""" + grab("setChannelEnabled")
        got = self.run_js_async(setup, """
const p = setChannelEnabled(1, false);
const visit2 = {channels: [{id: 1, enabled: true, guide: {station_id: "new"}}]};
S = visit2;
resolvers[0].res({id: 1, enabled: false, guide: {station_id: "stale"}});
await p;
return [visit2.channels[0].enabled, visit2.channels[0].guide.station_id, calls];""")
        # Round 35: the later visit reloads its records instead of taking the stale merge.
        self.assertEqual(got, [True, "new", [False, ["reload"]]])

    def test_offer_unsaved_drops_only_permanent_refusals(self):
        # Rounds 35-36: a keep-one refusal (400 with code keep_one_enabled) drops its entry with a
        # discard toast; any other 400 (a game-held number, a clash) is recoverable and stays saved.
        setup = """
const calls = [];
const entry = { id: 2, streams: [{ provider: "p1", stream_id: "1", disabled: true }] };
const store = { v: JSON.stringify({ at: 1, entries: [entry] }) };
const localStorage = { getItem: () => store.v,
  setItem: (k, v) => { store.v = v; calls.push(["setItem", v]); },
  removeItem: () => { store.v = null; calls.push(["removeItem"]); } };
const confirmDialog = async () => true;
let errCode = "keep_one_enabled";
const api = { updateChannel: async () => { const e = new Error("refused"); e.status = 400; e.body = errCode ? { code: errCode } : {}; throw e; },
              applyChannels: async () => {} };
const toast = (...a) => calls.push(["toast", ...a]);
let S = null;
""" + grab("offerUnsaved")
        got = self.run_js_async(setup, """
await offerUnsaved();
const first = [store.v, calls.slice()];
calls.length = 0;
errCode = null;
store.v = JSON.stringify({ at: 1, entries: [entry] });
await offerUnsaved();
return [...first, store.v !== null, calls];""")
        self.assertEqual(got, [None, [["removeItem"],
                                      ["toast", "Some changes discarded", "1 discarded.", "warn"]],
                               True,
                               [["setItem", json.dumps({"at": 1, "entries": [
                                   {"id": 2, "streams": [{"provider": "p1", "stream_id": "1", "disabled": True}]}]},
                                   separators=(",", ":"))],
                                ["toast", "Changes not saved",
                                 "They will be offered again next time. (1 still not saved)", "warn"]]])

    def test_follow_reconcile_failure_never_replaces_a_checked_view_with_an_unchecked_one(self):
        # Rounds 24-27: a depth-2 read that is both mismatched and unchecked, whose quiet reload
        # fails, keeps the last check's diffs over the response's current Coax rows (historical,
        # not current) and retries next follow.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let reloadCalls = 0;
const rowNow = { key: "main:coax-1", lineup: "main", channel: 1, game: false, number: "40", name: "Current", station: "", diff: [] };
const api = { lineupView: async () => ({ checked: false, error: "x", checked_at: 0, lineups: [],
  rows: [rowNow], not_sent: {"1": "off"}, extra: [], others: [] }) };
const reload = async () => { reloadCalls++; if (reloadCalls === 1) return false;
  S.channels = [{ id: 1, enabled: false, name: "Ch1" }]; return true; };
const renderView = () => {};
const toastError = () => {};
let S = { channels: [{ id: 1, enabled: true, name: "Ch1" }],
          view: { checked: true, checked_at: 777, error: "",
                  rows: [{...rowNow, name: "Good", diff: ["number"]}], not_sent: {}, extra: [], others: [] } };
globalThis.setTimeout = () => 4242;
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
await loadView(2);
const afterFail = [reloadCalls, S.view.checked, S.view.rows[0].name, S.view.rows[0].diff.join(","),
                   S.view.not_sent["1"], S.view.stale === true, S.view.checked_at];
await loadView(2);
return [...afterFail, reloadCalls, S.channels[0].enabled];""")
        self.assertEqual(got, [1, True, "Current", "number", "off", True, 777, 2, False])

    def test_canceling_the_large_catalog_add_refocuses_inside_the_panel(self):
        # Round 24: canceling the >500 confirmation returns focus to the catalog search inside
        # the panel (not to body, where Escape/Tab handling would be stranded outside it).
        setup = """
const calls = [];
const catQ = { focused: false, focus() { this.focused = true; } };
const $ = (sel) => sel === "#catQ" ? catQ : null;
const root = {};
const confirmDialog = async () => false;
const fmtInt = (n) => String(n);
const api = { bulkAdd: async (b) => { calls.push(["bulkAdd", b]); return {created: []}; } };
const toast = () => {}, toastError = () => {};
const reload = async () => {}, loadCatalog = () => {};
let S = { lineup: "", cat: { selected: new Map(Array.from({length: 501}, (_, i) => [String(i), {provider: "p1", stream_id: String(i)}])) } };
""" + grab("addFromCatalog")
        got = self.run_js_async(setup, """
await addFromCatalog();
return [catQ.focused, calls];""")
        self.assertEqual(got, [True, []])

    def test_retired_only_extra_does_not_extend_the_recheck_chain(self):
        # Round 24: a view whose only extra is a retired part schedules the 300 s follow, not a
        # 6 s recheck; a syncable extra (switched-on, served part) schedules the recheck.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let view = { checked: true, error: "", lineups: [{id: "main", name: "Main", added: true, number_note: ""}],
             rows: [], not_sent: {}, extra: [{lineup: "main", id: "coax-old", number: "41", name: "Old", retired: "hls"}], others: [] };
const api = { lineupView: async () => view };
const reload = async () => true;   // the channel-1 mismatch it cannot clear is not what is timed here
const renderView = () => {};
const toastError = () => {};
let S = { channels: [{ id: 1, enabled: true, name: "Ch1" }], view: null };
const timers = [];
globalThis.setTimeout = (fn, ms) => { timers.push([fn, ms]); return timers.length; };
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
await loadView(2);
const retiredOnly = timers[timers.length - 1][1];
view = {...view, extra: [{lineup: "main", id: "coax-old", number: "41", name: "Old"}]};
await loadView(2);
return [retiredOnly, timers[timers.length - 1][1]];""")
        self.assertEqual(got, [300000, 6000])


    def test_recheck_chain_stops_into_the_follow_when_the_difference_clears(self):
        # Round 25: a difference that clears before the cap stops the 6 s chain into the
        # 300 s follow at the very next read, not only at depth 10.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let viewCalls = 0;
const rowOf = (diff) => ({ key: "main:coax-1", lineup: "main", channel: 1, game: false, number: "40", name: "Ch1", station: "", diff });
let view = { checked: true, error: "", lineups: [{id: "main", name: "Main", added: true, number_note: ""}],
             rows: [rowOf(["number"])], not_sent: {}, extra: [], others: [] };
const api = { lineupView: async () => { viewCalls++; return view; } };
const renderView = () => {};
const toastError = () => {};
let S = { channels: [{ id: 1, enabled: true, name: "Ch1" }], view: null };
const realSetTimeout = globalThis.setTimeout;
const timers = [];
globalThis.setTimeout = (fn, ms) => { timers.push([fn, ms]); return timers.length; };
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
const tick = () => new Promise((r) => realSetTimeout(r, 10));
await loadView(2);
const first = timers[timers.length - 1][1];
view = {...view, rows: [rowOf([])]};
timers[timers.length - 1][0]();
await tick();
return [first, timers[timers.length - 1][1], viewCalls];""")
        self.assertEqual(got, [6000, 300000, 2])

    def test_stale_checked_view_is_labeled_historical_and_offers_no_sync(self):
        # Round 25: a preserved checked view from before the DVR stopped answering is labeled
        # historical and offers no Sync based on it.
        setup = """
const esc = (s) => String(s);
const fmtInt = (n) => String(n);
const fmtAgo = () => "just now";
const icon = () => "";
let S = { view: {checked: true, checked_at: 0, error: "", stale: true,
    lineups: [{id: "main", name: "Main", added: true, number_note: ""}],
    rows: [{key: "main:coax-1", lineup: "main", channel: 1, game: false, number: "40", name: "Ch1", station: "", diff: ["number"]}],
    extra: [], not_sent: {}, others: [], matches: {}},
  channels: [], tab: "dvr", lineup: "", lineupNames: {main: "Main"}, selected: new Set(), pending: new Map()};
""" + grab("viewHeadHtml")
        got = self.run_js(setup, """
const staleHtml = viewHeadHtml();
delete S.view.stale;
const freshHtml = viewHeadHtml();
S.view.rows[0].diff = [];
const matchesHtml = viewHeadHtml();
S.view.lineups[0].over_limit = 4; S.view.lineups[0].source_limit = 25;
const overflow = viewHeadHtml();
if (!overflow.includes("first 25 channels") || !overflow.includes("4 beyond") || overflow.includes("Everything matches")) throw Error(overflow);
delete S.view.lineups[0].over_limit;
S.view.lineups[0].refused = true;
const refusedHtml = viewHeadHtml();
S.view.lineups[0].added = false;
const refusedMissingHtml = viewHeadHtml();
return [staleHtml.includes("not answering now"), staleHtml.includes('data-act="dvr-sync"'),
        freshHtml.includes('data-act="dvr-sync"'), matchesHtml.includes("Everything matches"),
        refusedHtml.includes("Everything matches"), refusedHtml.includes("shares a Channels DVR source"),
        refusedMissingHtml.includes("is not added to Channels DVR")];""")
        # Rounds 38-40: a refused part blocks the "Everything matches" claim (its channels were
        # never compared), the header names the clash, and a refused lineup is not also called
        # not-added when its writable part is the one missing.
        self.assertEqual(got, [True, False, True, True, False, True, False])

    def test_failed_header_sync_still_refreshes_the_comparison(self):
        # Round 25: a Sync that fails after a partial push still re-reads the lineup view (the
        # server may have landed part of it), after reporting the failure.
        setup = """
const calls = [];
const api = { syncLineupDvr: async (lid) => { calls.push(["sync", lid]); throw new Error("boom"); } };
const busy = async (btn, fn) => { await fn(); };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (what, err) => calls.push(["toastError", what, err && err.message]);
const loadView = () => calls.push(["loadView"]);
let S = {};
const a = { dataset: { act: "dvr-sync", lineup: "main" },
            closest: (s) => (s === "[data-act]" ? a : null) };
""" + grab("onClick")
        got = self.run_js_async(setup, """
const t = { matches: () => false, closest: (s) => (s === "[data-act]" ? a : null), dataset: a.dataset };
await onClick({ target: t });
return calls;""")
        self.assertEqual(got, [["sync", "main"], ["toastError", "Sync failed", "boom"], ["loadView"]])


    def test_recheck_chain_stops_at_the_follow_when_the_difference_clears(self):
        # Round 26: clearing the difference before the cap stops the chain into the follow at
        # the next read, not only at depth 10.
        setup = """
let viewSeq = 0;
let viewTimer = null;
let followSt = null;
let viewCalls = 0;
const rowOf = (diff) => ({ key: "main:coax-1", lineup: "main", channel: 1, game: false, number: "40", name: "Ch1", station: "", diff });
let view = { checked: true, error: "", lineups: [{id: "main", name: "Main", added: true, number_note: ""}],
             rows: [rowOf(["number"])], not_sent: {}, extra: [], others: [] };
const api = { lineupView: async () => { viewCalls++; return view; } };
const renderView = () => {};
const toastError = () => {};
let S = { channels: [{ id: 1, enabled: true, name: "Ch1" }], view: null };
const realSetTimeout = globalThis.setTimeout;
const timers = [];
globalThis.setTimeout = (fn, ms) => { timers.push([fn, ms]); return timers.length; };
globalThis.clearTimeout = () => {};
""" + grab("onFollowVisible") + grab("armViewFollow") + grab("loadView")
        got = self.run_js_async(setup, """
const tick = () => new Promise((r) => realSetTimeout(r, 10));
await loadView(2);
const first = timers[timers.length - 1][1];
view = {...view, rows: [rowOf([])]};
timers[timers.length - 1][0]();
await tick();
return [first, timers[timers.length - 1][1], viewCalls];""")
        self.assertEqual(got, [6000, 300000, 2])

    def test_move_channel_with_a_missing_id_saves_nothing(self):
        # Round 26: a row refresh removing the dragged (or target) channel mid-drag cancels the
        # move instead of splicing at index -1 (the last channel) and saving that wrong order.
        setup = """
const calls = [];
const api = { reorder: async (ids) => { calls.push(ids); } };
const renderRows = () => {};
const toastError = () => {};
const loadView = () => {};
const $ = () => null;
const root = {};
let S = { channels: [{id: 1}, {id: 2}, {id: 3}] };
""" + grab("moveChannel")
        got = self.run_js_async(setup, """
await moveChannel(99, 2, true);
const afterFrom = [S.channels.map((c) => c.id), calls];
await moveChannel(1, 99, true);
return [...afterFrom, S.channels.map((c) => c.id), calls];""")
        self.assertEqual(got, [[1, 2, 3], [], [1, 2, 3], []])


    def test_successful_catalog_add_keeps_focus_in_the_panel(self):
        # Round 26: after a successful add (reload + catalog reload rebuild the frame), focus is
        # put back on the catalog search inside the panel, not lost to <body> where the catalog
        # Escape/Tab handling cannot see it.
        setup = """
const calls = [];
const catQ = { focused: false, focus() { this.focused = true; } };
const $ = (sel) => sel === "#catQ" ? catQ : null;
const root = {};
const confirmDialog = async () => true;
const fmtInt = (n) => String(n);
const api = { bulkAdd: async (b) => { calls.push(["bulkAdd", b.streams.length]); return { created: [{}, {}], skipped: [] }; } };
const toast = (...a) => calls.push(["toast", ...a]);
const toastError = (...a) => calls.push(["toastError", ...a]);
const reload = async () => { calls.push(["reload"]); };
const loadCatalog = async () => { calls.push(["loadCatalog"]); };
let S = { lineup: "", cat: { selected: new Map([["a", {provider: "p1", stream_id: "11"}], ["b", {provider: "p1", stream_id: "12"}]]) } };
""" + grab("addFromCatalog")
        got = self.run_js_async(setup, """
await addFromCatalog();
return [calls, catQ.focused];""")
        self.assertEqual(got, [[["bulkAdd", 2], ["toast", "Added 2 channels", "Run Auto-match to fill guide and backups.", "ok"],
                                ["reload"], ["loadCatalog"]], True])


if __name__ == "__main__":
    unittest.main()
