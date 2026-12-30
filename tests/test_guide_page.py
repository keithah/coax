"""The Guide page's own code, run in Node with the real ui.js helpers and a fake api (skipped without Node)."""
import json
import os
import re
import shutil
import subprocess
import unittest

WEB = os.path.join(os.path.dirname(__file__), "..", "app", "web")
NODE = shutil.which("node") or ("/usr/local/bin/node" if os.path.exists("/usr/local/bin/node") else None)

THREE = 1796587200          # 3:00 PM in New York, Sunday 2026-12-06
HALF, HOUR = 1800, 3600
SIX = THREE + 3 * HOUR

ROW = {"key": "c:1", "kind": "coax", "name": "Raccoon Network HD", "number": "206", "logo": "", "group": "",
       "source_name": "coax", "provider": "", "stream_id": "", "channel_id": 1, "state": "", "how": "own", "programs": []}


def read(*path):
    with open(os.path.join(WEB, *path), encoding="utf-8") as f:
        return f.read()


def plain(source):
    """A module as plain script: without its imports and exports."""
    return re.sub(r"^export ", "", re.sub(r"^import .*?;\n", "", source, flags=re.M | re.S), flags=re.M)


def program(start, stop, title="Cat Courtroom", subtitle=""):
    return {"start": start, "stop": stop, "title": title, "subtitle": subtitle}


def row(*programs, **more):
    return {**ROW, "programs": list(programs), **more}


@unittest.skipUnless(NODE, "node is not installed")
class GuidePageTests(unittest.TestCase):
    STORE = """const stored = {};
globalThis.localStorage = { getItem: (k) => (k in stored ? stored[k] : null), setItem: (k, v) => { stored[k] = String(v); },
  removeItem: (k) => { delete stored[k]; } };
"""

    def run_js(self, body, now=THREE + 600, tz="Asia/Tokyo", store=None):
        """What `body` returns, with the page's functions in reach. The browser is in Tokyo, coax in New York.
        `store` is script that sets up localStorage before the page loads (`stored` holds what it keeps)."""
        script = (store if store is not None else self.STORE) + """
globalThis.document = { addEventListener() {} };
globalThis.location = { origin: "http://coax:7780" };
const ui = (() => { %s; return { $, $$, can, esc, icon, fmtInt, fmtAgo, emptyState, checkHtml, busy, logo, cached }; })();
const { $, $$, can, esc, icon, fmtInt, fmtAgo, emptyState, checkHtml, busy, logo, cached } = ui;
const qs = (p) => "?" + new URLSearchParams(p);
const routes = { watch: (p) => "/api/watch" + qs(p), watchState: (wid) => "/api/watch/" + wid, watchStop: (wid) => "/api/watch/" + wid + "/stop",
  watchM3u: (p) => "/api/watch.m3u" + qs(p) };
// The player (pages/watch.js); a test can put another createPlayer in its place.
let { createPlayer, codecName, logoHtml, headHtml, providerOf, feedIdent } = (() => { %s; return { createPlayer, codecName, logoHtml, headHtml, providerOf, feedIdent }; })();
const asked = [];
const api = {};
for (const name of ["guide", "guideGrid", "guideAirings", "guideAiring", "guideAddOptions", "guideAdd", "guideBackupTargets", "setChannelStreams", "updateChannel", "guideWatch"])
  api[name] = (p, ...more) => new Promise((resolve, reject) => asked.push({ name, p, more, resolve, reject }));
const toasts = [], dropped = [], modals = [];
const toast = (...what) => toasts.push(what), toastError = (what, e) => toasts.push([what, e.message]), invalidate = (...keys) => dropped.push(...keys);
// An element that keeps what is set on it, and finds one such element for every selector.
const fake = (more = {}) => { const els = {}; return Object.defineProperties({ innerHTML: "", textContent: "", value: "", disabled: false, isConnected: true, dataset: {}, on: {}, els,
  classList: { add() {}, remove() {}, toggle() {}, contains: () => false }, matches: () => false, closest: () => null, contains: () => false, focus() {}, setAttribute() {},
  addEventListener(type, f) { this.on[type] = f; }, querySelector: (s) => els[s] ??= fake(), querySelectorAll: () => [],
  append(...kids) { for (const k of kids) { k.parent?.kids.splice(k.parent.kids.indexOf(k), 1); k.parent = this; (this.kids ??= []).push(k); } } }, Object.getOwnPropertyDescriptors(more)); };
// All a dialog shows: its own HTML and that of its parts.
const shownIn = (m) => [m.body.innerHTML, ...Object.values(m.body.els).map((e) => e.innerHTML)].join(" ");
const openModal = (options) => { const m = { options, el: fake(), body: fake({ innerHTML: options.body }), close() { if (m.closed) return; m.closed = true; options.onClose?.(); } }; modals.push(m); return m; };
document.activeElement = document.body = fake();
const settle = async () => { for (let i = 0; i < 5; i++) await new Promise(setImmediate); };
%s
Date.now = () => %d;
S = freshState();
S.narrow = { matches: false, removeEventListener() {} };
S.info = { zone: "America/New_York", dvr: { configured: true }, dvr_sources: [], providers: [], collections: [], has: {}, ages: [] };
(async () => { %s })().then((v) => { console.log(JSON.stringify(v)); process.exit(0); }, (e) => { console.error(e); process.exit(1); });
""" % (plain(read("ui.js")), plain(read("pages", "watch.js")), plain(read("pages", "guide.js")), now * 1000, body)
        out = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30, env={**os.environ, "TZ": tz})
        if out.returncode:
            raise AssertionError(out.stderr)
        return json.loads(out.stdout)

    def html(self, function, *args, **how):
        return self.run_js("return %s(%s);" % (function, ", ".join(json.dumps(a) for a in args)), **how)

    def spans(self, *programs):
        """[(left, width)] of the cells of a row from 3:00 to 6:00, in percent."""
        html = self.html("rowHtml", row(*programs), THREE, SIX)
        return [(float(a), float(b)) for a, b in re.findall(r"left:([\d.]+)%;width:([\d.]+)%", html)]

    # ---- cells and rows
    def test_cell_is_clipped(self):
        html = self.html("cellHtml", program(THREE - HALF, THREE + HALF), THREE, SIX)
        self.assertIn("left:0%;width:16.667%", html)
        self.assertIn("gd-earlier", html)
        self.assertIn("2:30 PM to 3:30 PM", html)
        late = self.html("cellHtml", program(SIX - HALF, SIX + HOUR), THREE, SIX)
        self.assertIn("left:83.333%;width:16.667%", late)
        self.assertNotIn("gd-earlier", late)

    def test_programs_after_the_window_are_not_drawn(self):
        # A grid answer for six hours, drawn in three after the page got wider.
        self.assertEqual(self.spans(program(THREE, THREE + HOUR), program(SIX, SIX + HOUR), program(SIX + HOUR, SIX + 2 * HOUR)),
                         [(0.0, 33.333)])

    def test_cell_is_a_button_with_a_full_label(self):
        html = self.html("rowHtml", row(program(THREE, THREE + HOUR, "Cat Courtroom", "The Missing Tuna")), THREE, SIX)
        self.assertRegex(html, r'<button [^>]*data-program data-row="c:1" data-start="%d"' % THREE)
        self.assertIn('aria-label="Cat Courtroom: The Missing Tuna, 3:00 PM to 4:00 PM, 206 Raccoon Network HD"', html)

    def test_cells_never_cover_each_other(self):
        cases = {
            "slight overlap": [program(THREE, THREE + HOUR + 300), program(THREE + HOUR, SIX)],
            "one minute": [program(THREE, THREE + 60), program(THREE + 60, THREE + 120), program(THREE + 120, SIX)],
            "one minute at the end": [program(THREE, SIX - 60), program(SIX - 60, SIX + HOUR)],
            "one inside another": [program(THREE, SIX), program(THREE + HOUR, THREE + HOUR + HALF)],
            "the same twice": [program(THREE, THREE + HOUR), program(THREE, THREE + HOUR), program(THREE + HOUR, SIX)],
            "a hundred": [program(THREE + i * 60, THREE + i * 60 + 60) for i in range(100)],
        }
        for name, programs in cases.items():
            with self.subTest(name):
                spans = self.spans(*programs)
                self.assertEqual(len(spans), len({p["start"] for p in programs}))
                end = 0
                for left, width in spans:
                    self.assertGreaterEqual(left, end - 0.01)
                    self.assertGreaterEqual(width, 0.9 if name == "a hundred" else 2.2)
                    end = left + width
                self.assertLessEqual(end, 100.01)

    def test_a_gap_stays_a_gap(self):
        self.assertEqual(self.spans(program(THREE, THREE + HALF), program(THREE + HOUR, THREE + 2 * HOUR)),
                         [(0, 16.667), (33.333, 33.333)])

    def test_matched_by_name_label(self):
        show = program(THREE, SIX)
        place = {k: v for k, v in row(how="name").items() if k != "programs"}
        airing = {**show, "desc": "", "image": "", "counts": {"yours": 1, "dvr": 0, "providers": 0},
                  "places": {"yours": [place], "dvr": [], "providers": []}}
        for function, args in (("rowHtml", (row(show, how="name"), THREE, SIX)),
                               ("nowNextHtml", (row(show, how="name"), THREE)), ("airingHtml", (airing,))):
            with self.subTest(function):
                self.assertIn("matched by name", self.html(function, *args))
        for how in ("own", "id", ""):
            self.assertNotIn("matched by name", self.html("rowHtml", row(show, how=how), THREE, SIX))

    def test_no_guide_row(self):
        for function, args in (("rowHtml", (THREE, SIX)), ("nowNextHtml", (THREE,))):
            with self.subTest(function):
                none = self.html(function, row(how=""), *args)
                self.assertIn("No guide", none)
                self.assertNotIn("data-program", none)
                # It has a guide, only not for these hours.
                hours = self.html(function, row(how="own"), *args)
                self.assertNotIn("No guide", hours)
                self.assertIn("Nothing listed at this time", hours)

    def test_stream_state_tags(self):
        stream = {"kind": "stream", "source_name": "Provider B"}
        self.assertIn(">Added<", self.html("rowHtml", row(state="added", **stream), THREE, SIX))
        self.assertIn(">Added, turned off<", self.html("rowHtml", row(state="off", **stream), THREE, SIX))
        self.assertNotIn("Added", self.html("rowHtml", row(state="", **stream), THREE, SIX))

    def test_a_stream_says_its_provider_and_group(self):
        stream = {"kind": "stream", "source_name": "FastChannels", "group": "ESPN"}
        self.assertIn(">FC - ESPN<", self.html("rowHtml", row(fc=True, **stream), THREE, SIX))
        stream = {"kind": "stream", "source_name": "Provider B", "group": "Sports"}
        self.assertIn(">Provider B - Sports<", self.html("rowHtml", row(fc=False, **stream), THREE, SIX))
        self.assertIn(">Provider B<", self.html("rowHtml", row(fc=False, **{**stream, "group": ""}), THREE, SIX))

    def test_a_coax_channel_says_its_main_streams_provider_and_group(self):
        coax = {"kind": "coax", "source_name": "coax"}
        self.assertIn(">FC - Fubo TV<", self.html("rowHtml", row(feed="FC - Fubo TV", **coax), THREE, SIX))
        self.assertIn(">coax<", self.html("rowHtml", row(feed="", **coax), THREE, SIX))

    def test_logo_sources(self):
        for src, shown in (("https://logos.example/a.png", True), ("/logos/a.png", True), ("", False),
                           ("javascript:alert(1)", False), ("data:image/svg+xml,x", False), ("file:///a.png", False)):
            with self.subTest(src):
                html = self.html("rowHtml", row(logo=src), THREE, SIX)
                self.assertEqual("<img" in html, shown)
                self.assertIn('class="logo gd-logo"', html)      # the place stays, so names line up

    # ---- airings
    def airing(self, yours=0, dvr=0, providers=0, counts=None):
        def places(n, name):
            return [{**ROW, "key": "%s:%d" % (name, i), "name": "%s %d" % (name, i)} for i in range(n)]
        return {**program(THREE, SIX, "Raccoon Bowl", "Raccoons at Cats"), "row": "Tuner:1", "desc": "A game.", "image": "",
                "counts": {"yours": yours, "dvr": dvr, "providers": providers, **(counts or {})},
                "places": {"yours": places(yours, "Mine"), "dvr": places(dvr, "Tuner"), "providers": places(providers, "Stream")}}

    def test_airing_places_headings(self):
        headings = ("On your channels", "In Channels DVR", "Available from providers")
        for counts in ((1, 0, 0), (0, 2, 0), (0, 0, 3), (1, 1, 1)):
            html = self.html("airingHtml", self.airing(*counts))
            for heading, count in zip(headings, counts):
                self.assertEqual(heading in html, count > 0, (heading, counts))
            self.assertNotIn(" more</button>", html)
        self.assertEqual(re.findall(r'data-program data-row="(.*?)" data-start="(\d+)"', html), [("Tuner:1", str(THREE))])

    def test_on_now_only_while_the_airing_runs(self):
        for now, on in ((THREE - 60, False), (THREE + 600, True), (SIX - 1, True), (SIX, False), (SIX + 600, False)):
            self.assertEqual("On now" in self.html("airingHtml", self.airing(1), now=now), on, now)

    def test_airing_says_how_many_places_are_left_out(self):
        html = self.html("airingHtml", self.airing(providers=20, counts={"providers": 1234}))
        self.assertRegex(html, r'<button [^>]*data-program data-row="Tuner:1" data-start="%d"[^>]*>and 1,214 more</button>' % THREE)

    def test_airings_texts(self):
        got = self.run_js("""
const out = [];
for (const [q, airings] of [["", null], ["c", null], ["cat", { total: 0, more: false, items: [] }], ["cat", { total: 0, more: true, items: [] }]]) {
  kept.q = q; S.airings = airings; out.push([airingsHtml(), airingsLabel()]);
}
for (const [total, more] of [[12, false], [5000, true]]) { S.airings = { total, more, items: [] }; out.push(airingsLabel()); }
return out;""")
        self.assertIn("Type something to search every guide.", got[0][0])
        self.assertEqual(got[0], got[1])
        self.assertEqual(got[0][1], "Airings")
        self.assertIn("No airings found", got[2][0])
        self.assertEqual(got[2][1], "Airings (0)")
        self.assertIn("Too many matches. Add another word or a filter.", got[3][0])
        self.assertNotIn("No airings found", got[3][0])
        self.assertEqual(got[4:], ["Airings (12)", "Airings (5,000+)"])

    # ---- now and next
    def test_now_next(self):
        shows = [program(THREE - HOUR, THREE, "Over"), program(THREE, THREE + HOUR, "First"),
                 program(THREE + HOUR, THREE + 2 * HOUR, "Second"), program(THREE + 2 * HOUR, SIX, "Third")]
        html = self.html("nowNextHtml", row(*shows), THREE + 600)
        self.assertRegex(html, r"(?s)>Now<.*First.*>Next<.*Second")
        self.assertEqual(html.count("gd-nn on-air"), 1)
        pinned = self.html("nowNextHtml", row(*shows), THREE)
        self.assertEqual(pinned.count("gd-nn on-air"), 1)
        self.assertNotIn("Over", html)
        self.assertNotIn("Third", html)
        later = self.html("nowNextHtml", row(*shows), THREE + HOUR)      # a chosen time, not the time it is
        self.assertRegex(later, r"(?s)>4:00 PM<.*Second.*>Next<.*Third")
        self.assertNotIn(">Now<", later)
        self.assertNotIn("gd-nn on-air", later)
        overlap = row(program(THREE, SIX, "Long"), program(THREE + 300, THREE + 500, "Short"))
        self.assertNotIn("gd-nn on-air", self.html("nowNextHtml", overlap, THREE + 600))
        gap = self.html("nowNextHtml", row(shows[2]), THREE + 600)
        self.assertRegex(gap, r"(?s)>Now<.*Nothing listed.*>Next<.*Second")
        self.assertNotIn(">Next<", self.html("nowNextHtml", row(shows[1]), THREE + 600))

    def test_a_match_later_on_is_shown(self):
        def html(*hits, at=THREE + 600):
            shows = [program(THREE + i * HOUR, THREE + (i + 1) * HOUR, "Show %d" % i) for i in range(5)]
            return self.html("nowNextHtml", row(*[{**p, "hit": True} if i in hits else p for i, p in enumerate(shows)]), at)
        self.assertRegex(html(3, 4), r'(?s)>Now<.*Show 0.*>Next<.*Show 1.*>Later<.*data-start="%d".*Show 3' % (THREE + 3 * HOUR))
        self.assertNotIn("Show 4", html(3, 4))
        for hits in ((), (0,), (1,), (0, 3), (1, 3)):       # none, or one of the matches is on screen already
            with self.subTest(hits):
                self.assertNotIn(">Later<", html(*hits))
        self.assertNotIn(">Later<", html(0, at=THREE + HOUR + 600))       # it is over

    # ---- times
    def test_time_in_coax_zone(self):
        self.assertEqual(self.html("timeText", THREE, "America/New_York"), "3:00 PM")

    def test_days_are_days_in_coax_zone(self):
        late = THREE + 8 * HOUR     # 11:00 PM on December 6 in New York, December 7 in Tokyo
        days = self.run_js("return days();", now=late)
        self.assertEqual(len(days), 14)
        self.assertEqual(days[:3], [{"day": "2026-12-06", "text": "Today"}, {"day": "2026-12-07", "text": "Tomorrow"},
                                    {"day": "2026-12-08", "text": "Tue, Dec 8"}])
        self.assertEqual(days[-1]["day"], "2026-12-19")

    def test_days_and_times_when_the_clocks_change(self):
        # New York, 2026-11-01: 1:00 and 1:30 come twice. 2027-03-14: 2:00 and 2:30 never.
        back, ahead = 1793505600, 1805000400      # midnight of each
        self.assertEqual(self.run_js("return days().slice(0, 3).map((d) => d.day);", now=back - HALF),
                         ["2026-10-31", "2026-11-01", "2026-11-02"])
        times = "return slots(%d, %d).map((t) => timeText(t, S.info.zone));"
        self.assertEqual(self.run_js(times % (back + HOUR, back + 4 * HOUR)),
                         ["1:00 AM", "1:30 AM", "1:00 AM", "1:30 AM", "2:00 AM", "2:30 AM"])
        self.assertEqual(self.run_js(times % (ahead + HOUR, ahead + 3 * HOUR)), ["1:00 AM", "1:30 AM", "3:00 AM", "3:30 AM"])

    # ---- requests
    def test_query(self):
        got = self.run_js("""
const out = [query()];
Object.assign(kept, { q: "  cat   court ", source: "provider:p1", collection: "Cats", favorites: true, quality: "fhd", allGroups: true });
S.when = { day: "2026-12-07", time: "20:00" };
out.push(query());
kept.q = "c"; S.when = { start: 1796598000 };
out.push(query());
return out;""")
        self.assertEqual({k: v for k, v in got[0].items() if v}, {"hours": 3})
        self.assertEqual(got[1], {"q": "cat court", "source": "provider:p1", "collection": "Cats", "favorites": 1, "quality": "fhd",
                                  "all_groups": 1, "groups": "", "day": "2026-12-07", "time": "20:00", "hours": 3})
        self.assertEqual((got[2]["q"], got[2]["start"]), ("", 1796598000))

    # ---- groups
    GROUPS = """S.info.providers = [{ id: "p1", name: "One" }, { id: "p2", name: "Two" }];
S.info.groups = [{ key: "c:Sports ⚽", name: "Sports ⚽", provider: "", picked: true },
  { key: "p:p1:PPV: 1, 2", name: "PPV: 1, 2", provider: "p1", picked: true },
  { key: "p:p1:Kids", name: "Kids", provider: "p1", picked: false },
  { key: "p:p2:B", name: "B", provider: "p2", picked: true }];
"""

    def test_groups_in_query(self):
        got = self.run_js(self.GROUPS + """
kept.groups = ["c:Sports ⚽", "p:p1:PPV: 1, 2"];
kept.allGroups = true;
return [query().groups, filtered()];""")
        self.assertEqual(json.loads(got[0]), ["c:Sports ⚽", "p:p1:PPV: 1, 2"])
        self.assertTrue(got[1])
        self.assertEqual(self.run_js("return [query().groups, filtered()];"), ["", False])

    def test_groups_read_from_storage(self):
        store = self.STORE + 'stored["coax.guide.groups"] = JSON.stringify(["p:p2:B"]);\n'
        self.assertEqual(self.run_js("return kept.groups;", store=store), ["p:p2:B"])
        bad = self.STORE + 'stored["coax.guide.groups"] = "{not json";\n'
        self.assertEqual(self.run_js("return kept.groups;", store=bad), [])

    def test_gone_groups_dropped(self):
        got = self.run_js(self.GROUPS + """
kept.groups = ["p:p2:B", "p:p2:Gone", "c:Gone"];
dropGoneFilters();
return [kept.groups, JSON.parse(stored["coax.guide.groups"])];""")
        self.assertEqual(got, [["p:p2:B"], ["p:p2:B"]])

    def test_groups_kept_while_their_provider_is_missing(self):
        """A provider switched off, or whose catalog is not read yet, lists no groups: its ticks wait for it."""
        got = self.run_js(self.GROUPS + """
stored["coax.guide.groups"] = JSON.stringify(["p:p9:Off", "p:p2:B"]);
kept.groups = ["p:p9:Off", "p:p2:B"];
S.info.providers.push({ id: "p3", name: "Not read" });
kept.groups.push("p:p3:Later");
dropGoneFilters();
const one = [...kept.groups];
delete S.info.groups;
dropGoneFilters();
return [one, kept.groups, query().groups];""")
        self.assertEqual(got[0], ["p:p9:Off", "p:p2:B", "p:p3:Later"])
        self.assertEqual(got[1], got[0])
        self.assertEqual(got[2], "")

    def test_every_group_of_a_place_is_sent_as_one_key(self):
        got = self.run_js(self.GROUPS + """
kept.allGroups = true;
kept.groups = ["c:Sports ⚽", "p:p1:PPV: 1, 2", "p:p1:Kids", "p:p2:B"];
const all = JSON.parse(query().groups);
kept.allGroups = false;
const picked = JSON.parse(query().groups);
kept.groups = ["p:p1:Kids"];
kept.allGroups = true;
return [all, picked, JSON.parse(query().groups)];""")
        # Your channels' groups go one by one: "c" would also take in a group added later.
        self.assertEqual(got, [["p:p1", "p:p2", "c:Sports ⚽"], ["p:p1", "p:p2", "c:Sports ⚽"], ["p:p1:Kids"]])

    def test_groups_follow_source(self):
        got = self.run_js(self.GROUPS + """
kept.groups = ["p:p1:PPV: 1, 2", "p:p2:B", "c:Sports ⚽"];
kept.source = "provider:p1";
const one = [sentGroups(), offeredGroups().map((g) => g.key)];
kept.source = "dvr:HDHR";
return [...one, sentGroups(), kept.groups.length];""")
        # A provider as the source shows none of your channels: their groups are not offered, and their ticks wait.
        self.assertEqual(got, [["p:p1:PPV: 1, 2"], ["p:p1:PPV: 1, 2"], ["c:Sports ⚽"], 3])

    def test_unpicked_groups_only_with_all_groups(self):
        got = self.run_js(self.GROUPS + """
kept.groups = ["p:p1:Kids"];
const before = sentGroups();
kept.allGroups = true;
return [before, sentGroups()];""")
        self.assertEqual(got, [[], ["p:p1:Kids"]])

    def test_groups_button(self):
        got = self.run_js(self.GROUPS + """
const before = filtersHtml();
kept.groups = ["c:Sports ⚽", "p:p1:PPV: 1, 2", "p:p2:B"];
kept.source = "provider:p1";
return [before, filtersHtml()];""")
        self.assertIn('data-groups aria-pressed="false">Groups</button>', got[0])
        self.assertIn('data-groups aria-pressed="true">Groups (1)</button>', got[1])
        self.assertNotIn("data-groups", self.run_js("return filtersHtml();"))

    def test_applying_the_dialog_keeps_groups_it_did_not_show(self):
        self.assertEqual(self.run_js('return mergeGroups(["a", "b", "c"], ["b", "c", "d"], ["c", "d"]);'),
                         ["a", "c", "d"])

    def test_clear_clears_groups(self):
        got = self.run_js(self.GROUPS + """
kept.groups = ["p:p2:B"];
saveGroups();
kept.allGroups = true;
const before = filtered();
resetFilters();
return [kept.groups, stored["coax.guide.groups"] ?? null, kept.source, before, kept.allGroups, filtered()];""")
        # "Include groups I haven't picked" is a filter too: Clear is on for it alone, and turns it off.
        self.assertEqual(got, [[], None, "", True, False, False])
        self.assertTrue(self.run_js("kept.allGroups = true; return filtered();"))

    def test_storage_failure(self):
        store = "globalThis.localStorage = { getItem() { throw new Error('denied'); }, setItem() { throw new Error('denied'); }, removeItem() { throw new Error('denied'); } };\nconst stored = {};\n"
        got = self.run_js(self.GROUPS + """
const at = kept.groups.length;
kept.groups = ["p:p2:B"];
saveGroups();
resetFilters();
return [at, kept.groups];""", store=store)
        self.assertEqual(got, [0, []])

    QUIET = "render = () => {}; renderBody = () => {}; renderControls = () => {}; renderMore = () => {}; watchEnd = () => {}; showState = () => {}; const grid = (rows, total) => ({ rows, total, start: %d, stop: %d });\n" % (THREE, SIX)

    def test_an_older_answer_is_dropped(self):
        got = self.run_js(self.QUIET + """
kept.q = "cat"; load();
kept.q = "cats"; load();
const names = asked.map((a) => [a.name, a.p.q]);
asked[2].resolve(grid([{ key: "new" }], 1)); asked[3].resolve({ items: [], total: 7, more: false });
await new Promise(setImmediate);
asked[0].resolve(grid([{ key: "old" }], 1)); asked[1].reject(new Error("late"));
await new Promise(setImmediate);
return { names, rows: S.grid.rows, total: S.airings.total, failed: S.failed };""")
        self.assertEqual(got["names"], [["guideGrid", "cat"], ["guideAirings", "cat"], ["guideGrid", "cats"], ["guideAirings", "cats"]])
        self.assertEqual((got["rows"], got["total"], got["failed"]), ([{"key": "new"}], 7, {}))

    def test_one_character_asks_nothing(self):
        got = self.run_js(self.QUIET + """
const names = () => asked.splice(0).map((a) => { a.resolve(a.name === "guideGrid" ? grid([], 0) : { items: [], total: 0 }); return [a.name, a.p.q]; });
const type = async (q) => { kept.q = q; search(); const n = names(); await new Promise(setImmediate); return n; };
load(); names(); await new Promise(setImmediate);
return [await type("c"), await type("ca"), await type("ca "), await type("c"), await type("")];""")
        self.assertEqual(got, [[], [["guideGrid", "ca"], ["guideAirings", "ca"]], [], [["guideGrid", ""]], []])

    def test_a_failed_request_keeps_what_is_shown(self):
        got = self.run_js(self.QUIET + """
load(); asked.pop().resolve(grid([{ key: "a" }], 1)); await new Promise(setImmediate);
kept.q = "cat"; search(); const [g, a] = asked.splice(-2);
g.reject(new Error("no answer")); a.resolve({ items: [], total: 3, more: false }); await new Promise(setImmediate);
const failed = { ...S.failed }, rows = S.grid.rows; asked.length = 0;
retry();
return { failed, rows, again: asked.map((x) => [x.name, x.p.q]) };""")
        self.assertEqual(got, {"failed": {"grid": "no answer"}, "rows": [{"key": "a"}], "again": [["guideGrid", "cat"]]})

    # 50 of 120 rows and of 120 airings for "cat", then a search that fails for both.
    FAILED = """
const tick = () => new Promise(setImmediate), names = () => asked.splice(0).map((x) => [x.name, x.p.q, x.p.offset, x.p.limit]);
const list = Array.from({ length: 50 }, (_, i) => ({ key: "r" + i }));
kept.q = "cat"; load();
asked[0].resolve(grid([...list], 120)); asked[1].resolve({ items: [...list], total: 120, more: false }); await tick(); asked.length = 0;
kept.q = "zebra"; search(); for (const x of asked.splice(0)) x.reject(new Error("no answer " + x.name)); await tick();
"""
    NO_ANSWER = {"grid": "no answer guideGrid", "airings": "no answer guideAirings"}

    def test_a_list_whose_replacement_failed_is_not_paged(self):
        got = self.run_js(self.QUIET.replace("watchEnd = () => {};", "") + """
let watched = 0;
globalThis.IntersectionObserver = class { observe() { watched++; } disconnect() {} };
const end = { innerHTML: "" };
root = { querySelector: () => end };
S.narrow = { matches: false };""" + self.FAILED + """
watched = 0;
for (kept.view of ["grid", "airings"]) { S[kept.view].pageFailed = true; watchEnd(); S[kept.view].pageFailed = false; watchEnd(); }
loadMore("grid"); loadMore("airings"); await tick();
return { asked: names(), watched, end: end.innerHTML, failed: S.failed };""")
        self.assertEqual(got, {"asked": [], "watched": 0, "end": "", "failed": self.NO_ANSWER})

    def test_try_again_asks_for_everything_that_failed(self):
        got = self.run_js(self.QUIET + self.FAILED + """
loadMore("grid"); loadMore("airings"); await tick(); asked.length = 0;
retry();
return names();""")
        self.assertEqual(got, [["guideGrid", "zebra", 0, 50], ["guideAirings", "zebra", 0, 50]])

    def test_the_same_search_after_a_failure_asks_again(self):
        got = self.run_js(self.QUIET + self.FAILED + """
loadMore("grid"); loadMore("airings"); await tick(); asked.length = 0;
kept.q = "zebra "; search();
return names();""")
        self.assertEqual(got, [["guideGrid", "zebra", 0, 50], ["guideAirings", "zebra", 0, 50]])

    def test_try_again_after_another_time_keeps_the_place(self):
        got = self.run_js(self.QUIET + """
renderTime = () => {};
load(); asked.pop().resolve(grid(Array.from({ length: 150 }, () => ({})), 155)); await new Promise(setImmediate);
goTo({ day: "2026-12-09", time: "15:00" }); asked.pop().reject(new Error("x")); await new Promise(setImmediate);
retry();
return asked.map((x) => [x.p.day, x.p.limit]);""")
        self.assertEqual(got, [["2026-12-09", 150]])

    def test_another_time_keeps_the_place_in_a_long_list(self):
        # The server gives 200 rows in one. The time is the same for all of them, also of "now".
        got = self.run_js(self.QUIET + """
const rows = (from, n) => Array.from({ length: n }, (_, i) => ({ key: "r" + (from + i) })), out = [];
renderTime = () => {};
load(); asked.pop().resolve(grid(rows(0, 450), 570)); await settle();
const answer = async (from, n) => { const { p, resolve } = asked.pop(); out.push([p.offset, p.limit, p.day || "", p.start ?? 0]); resolve(grid(rows(from, n), 570)); await settle(); };
const shown = S.grid; goTo({ day: "2026-12-09", time: "15:00" });
await answer(0, 200); await answer(200, 200); out.push(S.grid === shown); await answer(400, 50);
out.push(S.grid.rows.map((r) => r.key).join() === rows(0, 450).map((r) => r.key).join(), asked.length);
goTo({}); await answer(0, 200); goTo({ day: "2026-12-10", time: "15:00" }); asked.shift().resolve(grid(rows(200, 200), 570)); await settle();      // dropped
return [...out, asked.length];""")
        start = got[1][3]
        self.assertTrue(start)
        self.assertEqual(got, [[0, 200, "2026-12-09", 0], [200, 200, "", start], True, [400, 50, "", start], True, 0,
                               [0, 200, "", 0], 1])

    def test_the_next_page_belongs_to_the_list_on_screen(self):
        got = self.run_js(self.QUIET + """
const rows = (from) => Array.from({ length: 50 }, (_, i) => ({ key: "r" + (from + i) }));
load(); asked.pop().resolve(grid(rows(0), 120)); await new Promise(setImmediate);
kept.q = "typed, not asked yet";
loadMore("grid"); loadMore("grid");
const page = asked.splice(0);
page[0].resolve(grid(rows(50), 120)); await new Promise(setImmediate);
const have = S.grid.rows.length;
loadMore("grid"); asked.pop().resolve(grid([], 120)); await new Promise(setImmediate);
loadMore("grid");
return { asked: page.map((a) => a.p), have, then: asked.length };""")
        self.assertEqual([{k: v for k, v in p.items() if v} for p in got["asked"]],
                         [{"hours": 3, "start": THREE, "offset": 50, "limit": 50}])
        self.assertEqual((got["have"], got["then"]), (100, 0))      # an empty page is the end

    # ---- the menus and the arrows
    # The real renderTime, on elements that only keep what is set.
    MENUS = """
renderBody = () => {}; renderControls = () => {}; watchEnd = () => {}; showState = () => {}; renderAges = () => {}; drawNow = () => {};
const els = {}; root = { querySelector: (s) => (s === ".gd-now" ? null : els[s] ??= { innerHTML: "", value: "", disabled: true, setAttribute(name, value) { this[name] = value; } }), querySelectorAll: () => [] };
const menus = () => [els["#gdDay"].value, els["#gdTime"].value];
const answer = async (start) => { asked.pop().resolve({ rows: [{}], total: 1, start, stop: start + 10800 }); await new Promise(setImmediate); };
load(); await answer(%d);
""" % THREE

    def test_an_arrow_starts_from_the_time_chosen_last(self):
        got = self.run_js(self.MENUS + """
const out = [], last = () => { const { day, time, start } = asked.pop().p; return { day, time, start }; };
goTo({ day: "2026-12-09", time: "20:00" }); move(1); out.push(last(), menus());      // before the answer
goTo({ day: "2026-12-09", time: "20:00" }); asked.pop().reject(new Error("x")); await new Promise(setImmediate);
move(-1); out.push(last(), menus());                                                  // after a failure
move(-1); out.push(last(), menus());
goTo({}); move(1); out.push(last(), menus());                                         // Now
goTo({ day: "2026-12-06", time: "01:00" }); move(-1); move(1); out.push(last(), menus());
return out;""")
        nine = THREE + 3 * 24 * HOUR + 5 * HOUR       # Wednesday, 8:00 PM
        self.assertEqual(got, [{"start": nine + 3 * HOUR}, ["2026-12-09", "23:00"], {"start": nine - 3 * HOUR}, ["2026-12-09", "17:00"],
                               {"start": nine - 6 * HOUR}, ["2026-12-09", "14:00"], {"start": SIX}, ["2026-12-06", "18:00"],
                               {"start": THREE - 12 * HOUR}, ["2026-12-06", "03:00"]])

    def test_a_chosen_time_is_the_one_the_server_gives(self):
        # As Browser.start_of: a time the clocks skip is the next one there is, a time they repeat the first.
        back, ahead = 1793505600, 1805000400
        for day, time, at in (("2026-12-06", "15:00", THREE), ("2026-11-01", "01:30", back + HOUR + HALF),
                              ("2026-11-01", "02:00", back + 3 * HOUR), ("2027-03-14", "02:30", ahead + 2 * HOUR),
                              ("2027-03-14", "00:00", ahead)):
            with self.subTest(day=day, time=time):
                self.assertEqual(self.html("secOf", day, time), at)
        self.assertEqual(self.run_js('S.info.zone = "Asia/Kathmandu"; return clockOf(secOf("2026-12-06", "15:30"));'), "15:30")

    def test_the_day_menu_at_midnight(self):
        midnight = THREE + 9 * HOUR
        got = self.run_js(self.MENUS + """
const days = () => [...els["#gdDay"].innerHTML.matchAll(/value="(.*?)">(.*?)</g)].slice(0, 3).map((m) => m[2]), out = [];
goTo({ start: %d }); await answer(%d); asked.length = 0;
const at = (sec, focus) => { Date.now = () => sec * 1000; document.activeElement = { closest: () => focus }; tick(); out.push(days()); };
at(%d, null); at(%d, {}); at(%d, null);
return { out, menus: menus(), asked: asked.length };""" % (midnight - HOUR, midnight - HOUR, midnight - 60, midnight + 30, midnight + 90))
        before = ["Today", "Tomorrow", "Tue, Dec 8"]
        self.assertEqual(got, {"out": [before, before, ["Sun, Dec 6", "Today", "Tomorrow"]],      # not while a menu has the focus
                               "menus": ["2026-12-06", "23:00"], "asked": 0})

    def test_hours_that_ran_out_are_asked_for_again(self):
        # Not those of a time that was chosen.
        got = self.run_js(self.MENUS + """
const out = [], at = (sec) => { Date.now = () => sec * 1000; tick(); out.push(asked.map((x) => [x.p.day ?? "", x.p.start ?? "", x.p.limit])); };
const six = %d; document.activeElement = { closest: () => null };
at(six - 1); at(six); at(six + 60); asked[0]?.reject(new Error("x")); await settle(); asked.length = 0;
at(six + 120); if (asked.length) await answer(six); asked.length = 0; at(six + 180); out.push(menus());
goTo({ start: six }); await answer(six); asked.length = 0; at(six + 4 * 3600);
return out;""" % SIX)
        now = [["", "", 50]]
        self.assertEqual(got, [[], now, now, now, [], ["2026-12-06", "18:00"], []])

    def test_day_and_time_are_off_in_airings(self):
        got = self.run_js(self.MENUS + """
const off = () => ["#gdDay", "#gdTime", ".gd-prev", ".gd-next"].map((s) => els[s].disabled), out = [off()];
for (kept.view of ["airings", "grid"]) { renderTime(); out.push(off()); }
return out;""")
        self.assertEqual(got, [[False] * 4, [True] * 4, [False] * 4])

    # ---- first load and narrow screens
    def test_a_failed_first_load_has_no_skeleton(self):
        got = self.run_js("""
const box = {}, out = []; showState = () => {}; dropGoneFilters = renderFilters = renderAges = renderControls = renderTime = watchEnd = () => {};
renderBody = () => { box.html = kept.view === "grid" ? gridHtml() : airingsHtml(); };
const loading = () => /gd-loading/.test(box.html), fail = async () => { for (const x of asked.splice(0)) x.reject(new Error("x")); await new Promise(setImmediate); out.push(loading()); };
kept.q = "cat";
for (kept.view of ["grid", "airings"]) {
  S.failed = {}; renderBody(); out.push(loading());
  loadInfo(); await fail();                                             // what there is to filter by
  retry(); out.push(loading());
  asked.pop().resolve(S.info); await new Promise(setImmediate); await fail();      // the lists
  retry(); out.push(loading()); await fail();
}
return out;""")
        self.assertEqual(got, [True, False, True, False, True, False] * 2)

    def test_a_narrow_screen_asks_for_more_hours(self):
        got = self.run_js(self.QUIET + """
renderAges = placeAges = () => {}; S.narrow = { matches: true };
load(); asked[0].resolve({ ...grid([{}], 1), stop: %d }); await new Promise(setImmediate);
S.narrow = { matches: false }; onWidth();
return [asked.map((x) => x.p.hours), shownStop()];""" % (THREE + 6 * HOUR))
        self.assertEqual(got, [[6, 3], SIX])      # until the answer the grid draws three of the six

    # ---- details and actions
    STREAM = {**ROW, "key": "s:p1/1", "kind": "stream", "name": "US| Raccoon TV", "number": "", "source_name": "One", "provider": "p1",
              "stream_id": "1", "channel_id": None, "channel_name": ""}

    def test_actions_by_state(self):
        def actions(html):
            return re.findall(r'data-action="(\w+)"', html)
        for state, expected in (("", ["add", "backup"]), ("added", []), ("off", ["on", "backup"])):
            place = {**self.STREAM, "state": state, "channel_id": 7 if state else None, "channel_name": "Owl <TV>" if state else ""}
            airing = self.airing(providers=1)
            airing["places"]["providers"] = [place]
            for function, args in (("rowHtml", ({**place, "programs": []}, THREE, SIX)), ("nowNextHtml", ({**place, "programs": []}, THREE)),
                                   ("airingHtml", (airing,)), ("placesHtml", (airing,))):
                with self.subTest(state=state, function=function):
                    html = self.html(function, *args)
                    self.assertEqual(actions(html), expected)
                    self.assertIn('data-key="s:p1/1"', html)
                    self.assertEqual("Owl &lt;TV&gt;" in html, bool(state))
                    self.assertEqual("turned off" in html, state == "off")
        for kind in ("coax", "dvr"):
            self.assertEqual(actions(self.html("rowHtml", row(kind=kind), THREE, SIX)), [])

    def test_lineup_note(self):
        xmltv = {"mode": "xmltv", "station_id": "", "xmltv_id": "cats.us", "xmltv_provider": "p1"}
        station = {"mode": "gracenote", "station_id": "111", "xmltv_id": "", "xmltv_provider": ""}
        none, hint = {**station, "station_id": ""}, {**xmltv, "mode": "gracenote"}
        bare = {**xmltv, "xmltv_id": ""}
        no_xmltv = "This lineup does not use XMLTV guides, so the channel will have no guide there."
        no_station = "This lineup does not use Gracenote stations, so the channel will have no guide there."
        for lineup, guide, event, note in (
                ("gracenote", xmltv, False, no_xmltv), ("xmltv", station, False, no_station),
                ("gracenote", station, False, ""), ("xmltv", xmltv, False, ""),
                ("both", xmltv, False, ""), ("both", station, False, ""), ("per-channel", xmltv, False, ""), ("per-channel", station, False, ""),
                # No station yet: an XMLTV lineup sends the provider's id, if there is one.
                ("xmltv", none, False, no_station), ("xmltv", hint, False, ""), ("gracenote", hint, False, ""),
                # coax writes an event guide into every lineup that takes XMLTV, whatever the channel's guide says.
                *[(lineup, guide, True, no_xmltv if lineup == "gracenote" else "")
                  for lineup in ("gracenote", "xmltv", "both", "per-channel") for guide in (xmltv, bare, none, hint)]):
            with self.subTest(lineup=lineup, guide=guide, event=event):
                self.assertEqual(self.html("lineupNote", lineup, guide, event), note)

    # The stream in the grid, in two airings and in the open details, each drawn in an element that counts its changes.
    SHOWN = """
const stream = () => (%s), other = () => ({ ...stream(), key: "s:p1/2" }), drawn = {};
const holder = (key, name) => { let html = ""; return fake({ dataset: { key }, get innerHTML() { return html; }, set innerHTML(v) { html = v; (drawn[name] ??= []).push(v); } }); };
const box = fake({ scrollTop: 777, set innerHTML(v) { throw new Error("the list was drawn anew"); } });
const inPage = [holder("s:p1/1", "grid"), holder("s:p1/2", "other"), holder("s:p1/1", "first"), holder("s:p1/1", "second")];
root = fake({ querySelector: (s) => (s === "#gdBox" ? box : null), querySelectorAll: (s) => (s === "[data-key]" ? inPage : []) });
const places = (...providers) => ({ places: { yours: [], dvr: [], providers } });
S.grid = { rows: [stream(), other()], total: 155, values: {} }; S.airings = { items: [places(stream()), places(other(), stream())] }; S.details = places(stream());
S.dialogs.add({ el: fake({ querySelectorAll: (s) => (s === "[data-key]" ? [holder("s:p1/1", "details")] : []) }), close() {} });
const states = () => [S.grid.rows, ...[...S.airings.items, S.details].map((a) => a.places.providers)].map((rows) => rows.map((r) => r.state + (r.channel_name && " " + r.channel_name)));
""" % json.dumps(STREAM)

    def test_update_row_keeps_scroll(self):
        got = self.run_js(self.SHOWN + """
updateRow("s:p1/1", { state: "added", channel_id: 7, channel_name: "Raccoon TV" });
return { states: states(), drawn, top: box.scrollTop, asked: asked.length };""")
        added = "added Raccoon TV"
        self.assertEqual(got["states"], [[added, ""], [added], ["", added], [added]])
        self.assertEqual(sorted(got["drawn"]), ["details", "first", "grid", "second"])      # not the other row
        for html in got["drawn"].values():
            self.assertEqual(len(html), 1)
            self.assertIn("Raccoon TV", html[0])
            self.assertNotIn("data-action", html[0])
        self.assertEqual((got["top"], got["asked"]), (777, 0))

    def test_update_row_without_a_page(self):
        self.assertEqual(self.run_js('unmount(); updateRow("s:p1/1", { state: "added" }); return S;'), None)

    def test_the_next_page_after_an_action(self):
        # One stream became a backup, so a new list is a row shorter: the next page starts a row earlier.
        got = self.run_js(self.QUIET + """
const rows = (from, n) => Array.from({ length: n }, (_, i) => ({ key: "r" + (from + i) }));
load(); asked.pop().resolve(grid(rows(0, 50), 120)); await settle();
root = fake(); updateRow("r3", { state: "added" });
loadMore("grid"); const { offset } = asked[0].p; asked.pop().resolve(grid(rows(49, 50), 120)); await settle();
return [offset, S.grid.rows.length, new Set(S.grid.rows.map((r) => r.key)).size];""")
        self.assertEqual(got, [49, 99, 99])

    def test_a_page_of_rows_that_are_there_is_not_the_end(self):
        # A channel with the 50 streams shown is turned on. In the list of their provider they all stay.
        got = self.run_js(self.QUIET + """
const rows = (from, n) => Array.from({ length: n }, (_, i) => ({ key: "r" + (from + i) })), offsets = [];
load(); asked.pop().resolve(grid(rows(0, 50), 120)); await settle();
root = fake(); for (const r of rows(0, 50)) updateRow(r.key, { state: "added" });
for (let i = 0; i < 5; i++) { loadMore("grid"); const a = asked.pop(); if (a) { offsets.push(a.p.offset); a.resolve(grid(rows(a.p.offset, Math.min(50, 120 - a.p.offset)), 120)); await settle(); } }
return [offsets, S.grid.rows.map((r) => r.key)];""")
        self.assertEqual(got, [[0, 50, 100], ["r%d" % i for i in range(120)]])

    def test_an_action_while_the_next_page_is_out(self):
        # The page was asked for from 50, and then the list got a row shorter: r50 is at 49 now.
        got = self.run_js(self.QUIET + """
const rows = (from, n) => Array.from({ length: n }, (_, i) => ({ key: "r" + (from + i) })), offsets = [];
load(); asked.pop().resolve(grid(rows(0, 50), 120)); await settle();
root = fake(); loadMore("grid"); updateRow("r3", { state: "added" });
const answer = async (from) => { const a = asked.pop(); offsets.push(a.p.offset); a.resolve(grid(rows(from, 50), 119)); await settle(); };
await answer(51); if (asked.length) await answer(50);
return [offsets, S.grid.rows.map((r) => r.key), asked.length, S.waiting];""")
        self.assertEqual(got, [[50, 49], ["r%d" % i for i in range(100)], 0, {}])

    def test_a_list_asked_before_an_action_is_asked_again(self):
        # Asked while the stream was off, answered after it was turned on: it would show Turn on again.
        got = self.run_js(self.QUIET + """
const row = (state) => ({ key: "r1", state, channel_id: 7, channel_name: "Owl TV" });
const answer = async (state) => { const names = asked.map((a) => [a.name, a.p.offset]);
  for (const a of asked.splice(0)) a.resolve(a.name === "guideGrid" ? grid([row(state)], 1) : { items: [{ places: { yours: [], dvr: [], providers: [row(state)] } }], total: 1 });
  await settle(); return [names, S.grid?.rows[0].state, S.airings?.items[0].places.providers[0].state]; };
kept.q = "owl"; load(); root = fake(); updateRow("r1", { state: "added" });
return [await answer("off"), await answer("added"), asked.length];""")
        self.assertEqual(got, [[[["guideGrid", 0], ["guideAirings", 0]], None, None],
                               [[["guideGrid", 0], ["guideAirings", 0]], "added", "added"], 0])

    def test_airings_that_ended_do_not_hide_the_next_ones(self):
        # 50 of 101. Then two end, and the server leaves them out: what was next is two places earlier.
        # The page asks again from the last one's start. The browser's clock is ten minutes behind the server's, whose time counts.
        got = self.run_js(self.QUIET + """
const all = Array.from({ length: 101 }, (_, i) => ({ row: "c:" + i, start: %d, stop: %d + i * 600, title: "Cats", subtitle: "" }));
let now = %d; const offsets = [];
const answer = async () => { const a = asked.pop(); if (!a) return; const left = all.filter((x) => x.stop > now); offsets.push(a.p.offset);
  const at = a.p.offset + left.filter((x) => x.start < (a.p.since || 0)).length;
  a.resolve({ items: left.slice(at, at + 50), offset: at, total: left.length, more: false, now }); await settle(); };
kept.q = "cat"; load(); await answer(); asked.length = 0;
const later = (seconds) => { now += seconds; Date.now = () => (now - 600) * 1000; };
later(1300); loadMore("airings"); await answer(); await answer(); loadMore("airings"); await answer(); loadMore("airings");
return [offsets, S.airings.items.map((x) => x.row), asked.length];""" % (THREE - HOUR, THREE + 1200, THREE + 600), now=THREE)
        self.assertEqual(got, [[0, 50, 0, 50], ["c:%d" % i for i in range(101)], 0])

    def test_a_copy_that_ends_changes_the_order_of_the_airings(self):
        # 51 airings, 50 loaded. The last has a copy at 10:01 that is shown, and one at 9:59. The first ends, so it is now before
        # the 50th, at 10:00. Or: the second of three listings ends, and the first and third become one.
        got = self.run_js(self.QUIET + """
const airing = (i, start, more = {}) => ({ row: "c:" + i, start, stop: %d, title: "Cats", subtitle: "", places: { yours: [{ key: "c:" + i, start, said: "x" + i }], dvr: [], providers: [] }, ...more });
const T = %d, first = Array.from({ length: 50 }, (_, i) => airing(i, T - 4900 + i * 100)), out = [];
const last = first[49], merged = { ...first[0], places: { ...first[0].places, dvr: first[2].places.yours } };
for (const [before, after] of [
  [[...first, airing(50, T + 60)], [...first.slice(0, 49), airing(50, T - 60), last]],
  [[...first.slice(0, 1), { ...first[1], stop: T + 5 }, ...first.slice(2), airing(50, T + 60)], [merged, ...first.slice(3), airing(50, T + 60)]]]) {
  let all = before, now = T, pages = 0;
  const answer = async () => { const a = asked.pop(), at = a.p.offset + all.filter((x) => x.start < (a.p.since || 0)).length;
    a.resolve({ items: structuredClone(all.slice(at, at + a.p.limit)), offset: at, total: all.length, more: false, now }); await settle(); };
  kept.q = "cat"; load(); await answer(); asked.length = 0; all = after; now += 60;
  for (loadMore("airings"); asked.length && pages < 9; loadMore("airings")) { pages++; await answer(); }
  out.push([S.airings.items.map((x) => x.row).join() === before.map((x) => x.row).join(), S.airings.items.length, pages]);
}
return out;""" % (SIX, THREE), now=THREE)
        self.assertEqual(got, [[True, 51, 2]] * 2)

    def test_many_airings_at_one_start_on_a_slow_server(self):
        # 600 at each of two starts. A minute passes with every page, or with every eighth. The list goes on from what is there
        # with few requests, and is read to its end.
        got = self.run_js(self.QUIET + """
const out = [], T = %d;
for (const seconds of [61, 8]) {
  const all = Array.from({ length: 1200 }, (_, i) => ({ row: "c:" + i, start: T + (i < 600 ? 1800 : 3600), stop: T + 360000, title: "Cats", subtitle: "", places: {} }));
  let now = T, pages = 0, idle = 0, most = 0;
  const answer = async () => { const a = asked.pop(), at = a.p.offset + all.filter((x) => x.start < (a.p.since || 0)).length, had = S.airings?.items.length; now += seconds;
    a.resolve({ items: structuredClone(all.slice(at, at + a.p.limit)), offset: at, total: all.length, more: false, now }); await settle();
    idle = S.airings.items.length === had ? idle + 1 : 0; most = Math.max(most, idle); };
  kept.q = "cat"; load(); await answer(); asked.length = 0;
  for (loadMore("airings"); asked.length && pages < 400; loadMore("airings")) { pages++; await answer(); }
  out.push([S.airings.items.map((x) => x.row).join() === all.map((x) => x.row).join(), pages, most]);
}
return out;""" % THREE, now=THREE)
        self.assertEqual([g[0] for g in got], [True, True], got)
        self.assertLess(got[0][1], 110)
        self.assertLess(got[1][1], 45)
        self.assertLessEqual(max(g[2] for g in got), 7)

    def test_airings_that_end_while_the_list_catches_up_hide_none(self):
        # 50 on now end one after another, then 200 at one start, then 45 at starts of their own. Every request takes a while, and
        # once the user stops for five minutes in the middle.
        got = self.run_js(self.QUIET + """
const out = [], T = %d, airing = (row, start, stop) => ({ row, start, stop, title: "Cats", subtitle: "", places: {} });
for (const [ends, seconds, pause] of [[60, 31, 0], [10, 15, 0], [30, 15, 0], [60, 5, 300], [60, 1, 300]]) {
  const all = [...Array.from({ length: 50 }, (_, i) => airing("on" + i, T - 600, T + ends * (i + 1))), ...Array.from({ length: 200 }, (_, i) => airing("d" + i, T + 7200, T + 9000)),
    ...Array.from({ length: 45 }, (_, i) => airing("s" + i, T + 9000 + i * 1200, T + 10200 + i * 1200))];
  let now = T, pages = 0;
  const answer = async () => { const a = asked.pop(), left = all.filter((x) => x.stop > now), at = a.p.offset + left.filter((x) => x.start < (a.p.since || 0)).length;
    a.resolve({ items: structuredClone(left.slice(at, at + a.p.limit)), offset: at, total: left.length, more: false, now }); now += seconds; await settle(); };
  kept.q = "cat"; load(); await answer(); asked.length = 0;
  for (loadMore("airings"); asked.length && pages < 100; loadMore("airings")) { pages++; await answer(); if (S.airings.behind !== undefined) now += pause; }
  const have = new Set(S.airings.items.map((x) => x.row));
  out.push([all.filter((x) => x.stop > now && !have.has(x.row)).map((x) => x.row), have.size === S.airings.items.length, pages < 100]);
}
return out;""" % THREE, now=THREE)
        self.assertEqual(got, [[[], True, True]] * 5)

    def test_two_programs_at_one_start(self):
        pilot, finale, copy = (program(THREE, SIX, "Cats", s) for s in ("Pilot", "Finale", "Pilot"))
        shown = row(pilot, finale, copy, program(SIX, SIX + HOUR))
        for function, args in (("rowHtml", (THREE, SIX)), ("nowNextHtml", (THREE,))):
            with self.subTest(function):
                html = self.html(function, shown, *args)
                self.assertEqual(html.count('data-subtitle="Pilot"'), 1)
                self.assertNotIn('data-subtitle="Finale"', html)
                self.assertIn("1 more at this time", html)
                self.assertNotIn("more at this time", self.html(function, row(pilot, copy), *args))
        got = self.run_js("""
const row = %s, a = %s, out = []; kept.view = "grid"; S.grid = { values: {}, rows: [row] };
const more = (m) => m.body.els['[data-part="more"]'].innerHTML;
const open = async (p) => { watchDialog(row.key, p); const m = modals.at(-1), before = more(m); asked.pop().resolve({ ...a, subtitle: p.subtitle }); await settle(); return [m, before]; };
const [m, before] = await open(row.programs[0]);
for (const html of [before, more(m)]) out.push([html.match(/data-also="\\d+"/g), html.includes("Cats: Finale")]);
// Another program of the row at that time: in the same dialog, what plays goes on.
const button = { dataset: { also: "0" } }, watches = asked.filter((x) => x.name === "guideWatch").length;
m.el.on.click({ target: { closest: (s) => (s === "[data-also]" ? button : null) } });
out.push([!!m.closed, modals.length, asked.at(-1).p.subtitle, asked.filter((x) => x.name === "guideWatch").length - watches]); asked.length = 0;
out.push(more((await open(row.programs[3]))[0]).includes("data-also"));
kept.view = "airings"; S.airings = { values: {}, items: [] }; out.push(more((await open(row.programs[0]))[0]).includes("data-also"));
return out;""" % (json.dumps(shown), json.dumps(self.airing(yours=1))))
        self.assertEqual(got, [[['data-also="0"'], True]] * 2 + [[False, 1, "Finale", 0], False, False])

    def test_focus_on_another_program_stays_when_the_details_come(self):
        got = self.run_js("""
const row = %s, a = %s, out = []; kept.view = "grid"; S.grid = { values: {}, rows: [row] };
for (const missing of [false, true]) {
  watchDialog(row.key, row.programs[0]); const m = modals.at(-1), focused = [];
  m.body.els['[data-part="more"]'].els['[data-also="0"]'] = fake({ focus: () => focused.push(0) });
  document.activeElement = fake({ dataset: { also: "0" }, closest: (s) => (s === ".modal" ? m.el : null) });
  if (missing) asked.pop().reject(Object.assign(new Error("why"), { status: 404 })); else asked.pop().resolve(a);
  await settle(); out.push(focused.length); document.activeElement = document.body;
}
watchDialog(row.key, row.programs[0]); modals.at(-1).body.els['[data-part="more"]'].els['[data-also="0"]'] = fake({ focus: () => out.push("no") });
asked.pop().resolve(a); await settle(); return out;""" % (
            json.dumps(row(program(THREE, SIX, "Cats", "Pilot"), program(THREE, SIX, "Cats", "Finale"))), json.dumps(self.airing(yours=1))))
        self.assertEqual(got, [1, 1])

    def test_a_program_with_a_carriage_return_opens(self):
        # The browser makes every line end in an attribute "\\n".
        got = self.run_js(r"""
const p = { start: 5, title: "Cats\r\nin Court", subtitle: "One\rTwo" }, d = { start: "5", title: "Cats\nin Court", subtitle: "One\nTwo" };
return [isProgram(d, p), isProgram({ ...d }, d), isProgram({ ...d, subtitle: "Three" }, p), isProgram({ ...d, subtitle: "" }, { start: 5, title: p.title })];""")
        self.assertEqual(got, [True, True, False, True])

    def test_many_airings_about_to_end_do_not_stop_the_list(self):
        # 120 of 300 end together in half a minute, before the list is read to its end and then while it is.
        got = self.run_js(self.QUIET + """
const out = [];
for (const endsAt of [99, 3]) {
  const all = Array.from({ length: 300 }, (_, i) => ({ row: "c:" + i, start: %d, stop: i < 120 ? %d : %d, title: "Cats", subtitle: "" }));
  let now = %d, pages = 0;
  const answer = async () => { const a = asked.pop(), left = all.filter((x) => x.stop > now);
    const at = a.p.offset + left.filter((x) => x.start < (a.p.since || 0)).length;
    a.resolve({ items: left.slice(at, at + a.p.limit), offset: at, total: left.length, more: false, now }); await settle(); };
  kept.q = "cat"; load(); await answer(); asked.length = 0;
  for (loadMore("airings"); asked.length && pages < 20; loadMore("airings")) { if (++pages === endsAt) now += 60; await answer(); }
  out.push([pages, S.airings.items.map((x) => x.row).join() === all.map((x) => x.row).join()]);
}
return out;""" % (THREE - HOUR, THREE + 30, THREE + HOUR, THREE), now=THREE)
        self.assertEqual(got, [[5, True], [4, True]])

    def test_an_add_hides_none_of_the_next_airings(self):
        # 100 airings, two at each start, 50 loaded. The stream of ten of those is added with another guide: the ten leave the
        # server's list, the one at the last start is now on its channel, and three others came in earlier.
        got = self.run_js(self.QUIET + """
root = fake(); enterCell = () => {};
const airing = (i, key) => ({ row: key, start: %d + Math.floor(i / 2) * 60, stop: %d, title: "Cats", subtitle: "", places: { yours: [], dvr: [], providers: [{ key, start: %d + Math.floor(i / 2) * 60 }] } });
let all = Array.from({ length: 100 }, (_, i) => airing(i, i %% 5 === 4 ? "s:p1/1" : "s:p2/" + i)); const offsets = [];
const answer = async () => { const a = asked.pop(), at = a.p.offset + all.filter((x) => x.start < (a.p.since || 0)).length; offsets.push(at);
  a.resolve({ items: all.slice(at, at + a.p.limit).map((x) => structuredClone(x)), offset: at, total: all.length, more: false, now: %d }); await settle(); };
kept.q = "cat"; load(); await answer(); asked.length = 0;
const first = S.airings.items.map((x) => x.row), later = all.slice(50).map((x) => x.row).map((k) => (k === "s:p1/1" ? "c:7" : k));
updateRow("s:p1/1", { state: "added", channel_id: 7 });
all = [...[0, 0, 0].map((i, n) => airing(i, "c:9" + n)), ...all.flatMap((x, i) => (x.row !== "s:p1/1" ? [x] : i < 49 ? [] : [{ ...x, row: "c:7", places: { yours: [{ key: "c:7", start: x.start }], dvr: [], providers: [] } }]))];
for (loadMore("airings"); asked.length && offsets.length < 9; loadMore("airings")) await answer();
return [offsets, S.airings.items.map((x) => x.row).join() === [...first, ...later].join()];""" % (THREE, SIX, THREE, THREE))
        self.assertEqual(got, [[0, 18], True])

    def test_two_airings_with_streams_of_one_channel_are_two(self):
        # A channel that is turned off: its main stream and its backup have different guides.
        got = self.run_js(self.QUIET + """
const airing = (key, channel_id) => ({ row: key, start: 5, stop: %d, title: "Cats", subtitle: "", places: { yours: [], dvr: [], providers: [{ key, start: 5, said: "x", channel_id }] } });
const main = { ...airing("c:9"), said: "y", places: { yours: [{ key: "c:9", start: 5, said: "y" }], dvr: [], providers: [] } };     // it says something else
kept.q = "cat"; load(); asked.pop().resolve({ items: [airing("s:p1/1", 9)], total: 3, more: false, now: 1 }); await settle(); asked.length = 0;
loadMore("airings"); asked.pop().resolve({ items: [airing("s:p1/2", 9), main], offset: 1, total: 3, more: false, now: 1 }); await settle();
return S.airings.items.map((x) => x.row);""" % SIX)
        self.assertEqual(got, ["s:p1/1", "s:p1/2", "c:9"])

    def test_an_add_that_makes_the_next_airing_start_earlier(self):
        # One airing, with starts some minutes apart in two guides: the add changes which of them it shows.
        got = self.run_js(self.QUIET + """
root = fake(); enterCell = () => {};
const airing = (key, start) => ({ row: key, start, stop: %d, title: "Cats", subtitle: key, places: {} });
kept.q = "cat"; load(); asked.pop().resolve({ items: [airing("a", 1700)], total: 2, more: false, now: 1 }); await settle(); asked.length = 0;
updateRow("s:p1/1", { state: "added", channel_id: 7 }); loadMore("airings");
const { p, resolve } = asked.pop(), after = [airing("b", 1600), airing("a", 1700)].filter((x) => x.start >= p.since);
resolve({ items: after, offset: 2 - after.length, total: 2, more: false, now: 1 }); await settle();
return S.airings.items.map((x) => x.row);""" % SIX)
        self.assertEqual(got, ["a", "b"])

    def test_an_airing_that_shows_another_start_after_an_add_is_not_there_twice(self):
        # Its two guides are two minutes apart, and the add changes which of them it shows. Their own programs stay the same.
        got = self.run_js(self.QUIET + """
root = fake(); enterCell = () => {};
const airing = (row, start, at, subtitle = "") => ({ row, start, stop: %d, title: "Cats", subtitle, said: "x", places: { yours: [], dvr: [],
  providers: Object.entries(at).map(([key, start]) => ({ key, start, said: "x" })) } });
kept.q = "cat"; load();
asked.pop().resolve({ items: [airing("s:p1/1", 5000, { "s:p1/1": 5000, "s:p2/1": 4880 }), airing("s:p1/2", 5100, { "s:p1/2": 5100 })], total: 3, more: false, now: 1 });
await settle(); asked.length = 0; updateRow("s:p2/1", { state: "added", channel_id: 7 }); loadMore("airings");
const { p, resolve } = asked.pop(), late = airing("s:p1/3", 4300, { "s:p1/3": 4300 });       // up to three times START_SLACK earlier
resolve({ items: [late, airing("c:7", 4880, { "c:7": 4880, "s:p1/1": 5000 }, "Pilot"), airing("s:p1/2", 5100, { "s:p1/2": 5100 })].filter((x) => x.start >= p.since),
  offset: 0, total: 3, more: false, now: 1 }); await settle();
return S.airings.items.map((x) => x.row);""" % SIX)
        self.assertEqual(got, ["s:p1/1", "s:p1/2", "s:p1/3"])

    def test_two_airings_that_share_a_place_the_search_did_not_find_are_two(self):
        got = self.run_js(self.QUIET + """
const airing = (row) => ({ row, start: 5, stop: %d, title: "Cats", subtitle: row, said: row, places: { yours: [], dvr: [],
  providers: [{ key: row, start: 5, said: row }, { key: "s:p2/1", start: 5, said: null, channel_id: 7 }] } });
kept.q = "cat"; load(); asked.pop().resolve({ items: [airing("s:p1/1")], total: 2, more: false, now: 1 }); await settle(); asked.length = 0;
loadMore("airings"); asked.pop().resolve({ items: [airing("s:p1/2")], offset: 1, total: 2, more: false, now: 1 }); await settle();
return S.airings.items.map((x) => x.row);""" % SIX)
        self.assertEqual(got, ["s:p1/1", "s:p1/2"])

    def test_an_airing_that_got_a_place_of_one_on_screen_shows(self):
        # Two episodes at one start, and a guide without episode names that was with the first. The action takes the first one's
        # stream out of the server's list, and that guide goes with the second: which is on a stream, on a channel, or on many.
        got = self.run_js(self.QUIET + """
root = fake(); enterCell = () => {}; const out = [];
const airing = (row, keys, more = {}) => { const places = { yours: [], dvr: [], providers: [] };
  for (const key of keys) places[key[0] === "c" ? "yours" : "providers"].push({ key, start: 5000, said: ["s:p2/1", "c:7"].includes(key) ? "" : key });
  return { row, start: 5000, stop: %d, title: "Cats", subtitle: row, said: row, places, ...more }; };
const run = async (next, act) => { S.airings = null; kept.q = "cat"; load();
  asked.pop().resolve({ items: [airing("s:p1/1", ["s:p1/1", "s:p2/1"])], total: 2, more: false, now: 1 }); await settle(); asked.length = 0;
  act(); loadMore("airings"); asked.pop().resolve({ items: [next], offset: 0, total: 1, more: false, now: 1 }); await settle(); asked.length = 0;
  out.push(S.airings.items.length); };
const backup = () => updateRow("s:p1/1", { state: "added", channel_id: 9 }, false), add = () => updateRow("s:p1/1", { state: "added", channel_id: 7 });
await run(airing("s:p1/2", ["s:p1/2", "s:p2/1"]), backup);
await run(airing("c:9", ["c:9", "s:p2/1"]), backup);
await run(airing("s:p1/2", ["s:p1/2", "s:p2/1"], { counts: { yours: 0, dvr: 0, providers: 30 } }), backup);
await run(airing("c:7", ["c:7", "s:p2/1"]), add);             // the same one, on the new channel with another guide
await run(airing("c:8", ["c:8", "s:p2/1"]), () => updateRow("s:p1/1", { state: "added", channel_id: 8 }));       // that guide has another episode
await run(airing("s:p1/1", ["s:p1/1", "s:p1/9"], { counts: { yours: 0, dvr: 0, providers: 30 } }), add);      // one place moved up into the 20 listed
return out;""" % SIX)
        self.assertEqual(got, [2, 2, 2, 1, 2, 1])

    def test_two_programs_of_one_row_at_one_start_are_two(self):
        got = self.run_js(self.QUIET + """
const airing = (said) => ({ row: "c:1", start: 5, stop: %d, title: said, subtitle: "", said, places: { yours: [{ key: "c:1", start: 5, said }], dvr: [], providers: [] } });
kept.q = "cat"; load(); asked.pop().resolve({ items: [airing("a")], total: 2, more: false, now: 1 }); await settle(); asked.length = 0;
loadMore("airings"); asked.pop().resolve({ items: [airing("a"), airing("b")], offset: 0, total: 2, more: false, now: 1 }); await settle();
return S.airings.items.map((x) => x.said);""" % SIX)
        self.assertEqual(got, ["a", "b"])

    def test_the_count_grows_with_the_pages(self):
        # The server reads a broad search only as far as a page needs.
        got = self.run_js(self.QUIET + """
const items = (from) => Array.from({ length: 50 }, (_, i) => ({ row: "c:" + (from + i), start: %d, stop: %d, title: "Cats", subtitle: "" })), out = [];
let drawn = 0; renderControls = () => { drawn++; };
kept.q = "cat"; load(); asked.pop().resolve({ items: items(0), total: 80, more: true, now: %d }); await settle(); asked.length = 0;
out.push(airingsLabel(), hasMore("airings")); drawn = 0;
loadMore("airings"); asked.pop().resolve({ items: items(50), total: 100, more: false, now: %d }); await settle();
return [...out, airingsLabel(), hasMore("airings"), drawn > 0];""" % (THREE, SIX, THREE, THREE))
        self.assertEqual(got, ["Airings (80+)", True, "Airings (100)", False, True])

    def test_the_count_does_not_go_back_after_an_add(self):
        # The page after an add is a first one for the server, which then reads and counts less.
        got = self.run_js(self.QUIET + """
root = fake(); enterCell = () => {}; let n = 0; const out = [];
const answer = async (total, more) => { asked.pop().resolve({ items: [{ row: "c:" + n, start: 5000 + n, stop: %d, title: "Cats", subtitle: "", places: {} }], offset: n++, total, more, now: 1 });
  await settle(); asked.length = 0; out.push([airingsLabel(), hasMore("airings")]); };
kept.q = "cat"; load(); await answer(1967, true);
updateRow("s:p1/1", { state: "added", channel_id: 7 });
for (const [total, more] of [[650, true], [1960, true], [1950, false]]) { loadMore("airings"); await answer(total, more); }
updateRow("s:p1/1", { state: "added", channel_id: 7 }); loadMore("airings"); await answer(650, true);     // it was exact: no "+" again
S.airings.total = 9; loadMore("airings"); await answer(6, true);     // the last page: as far as the server reads
return out;""" % SIX)
        self.assertEqual(got, [["Airings (1,967+)", True], ["Airings (1,967+)", True], ["Airings (1,967+)", True], ["Airings (1,950)", True], ["Airings (1,950)", True], ["Airings (6+)", False]])

    def test_an_action_while_a_page_of_airings_is_out(self):
        got = self.run_js(self.QUIET + """
let n = 0; const places = (state) => ({ row: "c:" + n, start: n, places: { yours: [], dvr: [], providers: [{ key: "s:p1/1", start: n++, state }] } });
kept.q = "cat"; load(); asked.pop().resolve({ items: [places("")], total: 2, more: false }); await settle(); asked.length = 0;
root = fake(); loadMore("airings"); updateRow("s:p1/1", { state: "added" });
asked.pop().resolve({ items: [places("")], total: 2, more: false }); await settle();
const again = asked.map((a) => [a.name, a.p.offset, a.p.since]); asked.pop()?.resolve({ items: [places("added")], offset: 1, total: 2, more: false }); await settle();
return [again, S.airings.items.map((a) => a.places.providers[0].state), asked.length];""")
        self.assertEqual(got, [[["guideAirings", 0, 0]], ["added", "added"], 0])

    def test_details_of_one_of_two_programs_at_one_start(self):
        got = self.run_js(r"""
const programs = [["Cats", "Pilot"], ["Cats", ""], ['"Dogs" & <Owls>', "Pilot"]].map(([title, subtitle]) => ({ row: "c:1", start: %d, stop: %d, title, subtitle }));
const plain = (s) => s.replace(/&quot;/g, '"').replace(/&lt;/g, "<").replace(/&gt;/g, ">").replace(/&amp;/g, "&");
const button = (p) => {
  const el = fake({ dataset: {}, closest: (s) => (s === "button" ? el : null) });
  const html = airingHtml({ ...p, desc: "", places: { yours: [], dvr: [], providers: [] }, counts: {} }).match(/<button [^>]*>/)[0];
  for (const [, name, value] of html.matchAll(/data-(\w+)(?:="(.*?)")?/g)) el.dataset[name] = plain(value || "");
  return el;
};
S.grid = { values: {}, rows: [{ key: "c:1", programs }] }; S.airings = { values: {}, items: programs.map((p) => ({ ...p, places: { yours: [], dvr: [], providers: [] } })) };
const out = [], focused = [];
for (const view of ["grid", "airings"]) for (const p of programs) { kept.view = view; onClick({ target: button(p) }); const a = asked.pop().p; out.push([a.row, a.start, a.title, a.subtitle]); }
const shown = programs.map((p, i) => Object.assign(button(p), { focus() { focused.push(i); } }));
root = fake({ querySelectorAll: (s) => (s === "[data-program]" ? shown : []) });
for (const p of programs) refocus(button(p), null);
return [out, focused];""" % (THREE, SIX))
        self.assertEqual(got, [[["c:1", THREE, "Cats", "Pilot"], ["c:1", THREE, "Cats", ""],
                                ["c:1", THREE, '"Dogs" & <Owls>', "Pilot"]] * 2, [0, 1, 2]])

    def test_an_action_while_the_details_are_out(self):
        got = self.run_js(self.SHOWN + """
kept.view = "grid"; watchDialog("s:p1/1", { start: %d, stop: %d, title: "Cats" });
const details = (state) => ({ start: %d, stop: %d, title: "Cats", ...places({ ...stream(), state }), counts: { yours: 0, dvr: 0, providers: 1 } });
const airings = () => asked.filter((a) => a.name !== "guideWatch");
updateRow("s:p1/1", { state: "added" }); asked.pop().resolve(details("off")); await settle();
const again = airings().map((a) => a.name); asked.pop()?.resolve(details("added")); await settle();
return [again, S.details.places.providers[0].state, airings().length];""" % (THREE, SIX, THREE, SIX))
        self.assertEqual(got, [["guideAiring"], "added", 0])

    def test_focus_after_the_last_button_of_a_row_is_gone(self):
        # Rows without a guide: the one that was added has nothing left to focus.
        got = self.run_js("""
let focused; const line = (name, has) => { const button = has && fake({ focus() { focused = name; } }); return fake({ querySelector: () => button || null }); };
const at = (...has) => { const rows = has.map((h, i) => line(i, h)), box = fake({ focus() { focused = "box"; } });
  root = fake({ querySelectorAll: (s) => (s === ".gd-row" ? rows : []), querySelector: () => box });
  refocus(fake(), fake({ parentElement: rows[1], matches: (s) => s === ".gd-channel" })); return focused; };
return [at(true, true, true), at(true, false, false, true), at(true, false, false), at(false, false)];""")
        self.assertEqual(got, [1, 3, 0, "box"])

    def test_focus_after_an_action_in_the_details_stays_on_a_control_there(self):
        # A place without a button left has nothing after it to tab to in the dialog: Tab would leave it.
        got = self.run_js("""
let focused; const control = (name) => fake({ focus() { focused = name; } }), close = control("close"), box = control("box");
root = fake({ querySelector: () => box });
const dialog = fake({ querySelector: () => close }), at = (button) => {
  refocus(fake({ isConnected: false }), Object.assign(control("place"), { closest: (s) => (s === ".modal" ? dialog : null), querySelector: () => button })); return focused; };
return [at(control("Turn on")), at(null)];""")
        self.assertEqual(got, ["Turn on", "close"])

    TARGETS = [{"id": 7, "number": "206", "name": "Raccoon Network", "reason": "same name"}, {"id": 8, "number": "5.1", "name": "Café Owl", "reason": ""}]

    def test_backup_posts_append(self):
        got = self.run_js(self.SHOWN + """
backupDialog(S.grid.rows[0]); const m = modals[0], opened = asked.splice(0).map((a) => { a.resolve({ channels: %s }); return [a.name, a.p]; });
await settle();
const list = m.el.querySelector("#gdTargets"), find = m.el.querySelector("#gdFind"), button = m.el.querySelector(".btn-primary"), out = { opened, all: list.innerHTML, off: [button.disabled] };
const type = (q) => { find.value = q; find.on.input(); return list.innerHTML; };
out.found = ["cafe", "5 OWL", "206", "cafe 206"].map(type);
type(""); list.on.change({ target: { value: "8" } }); out.off.push(button.disabled);
type("raccoon"); out.off.push(button.disabled);                   // what is chosen is not hidden
type(""); list.on.change({ target: { value: "8" } });
const send = () => m.el.on.submit({ preventDefault() {} });
send(); send(); await settle(); out.sent = asked.map((a) => [a.name, a.p, ...a.more]);
asked.pop().reject(new Error("no <answer>")); await settle(); out.failed = [m.closed, m.el.querySelector(".gd-problem").innerHTML, button.disabled, states()[0][0]];
send(); asked.pop().resolve({ id: 8, name: "http://host.example/someuser/somepass" }); await settle();
return { ...out, closed: m.closed, states: states()[0], toasts, dropped };""" % json.dumps(self.TARGETS))
        self.assertEqual(got["opened"], [["guideBackupTargets", {"provider": "p1", "stream_id": "1"}]])
        self.assertRegex(got["all"], r"(?s)Raccoon Network.*same name.*Café Owl")
        self.assertEqual([("Raccoon" in h, "Owl" in h) for h in got["found"]], [(False, True), (False, True), (True, False), (False, False)])
        self.assertEqual(got["off"], [True, False, True])
        self.assertEqual(got["sent"], [["setChannelStreams", 8, [{"provider": "p1", "stream_id": "1"}], "append"]])      # once
        self.assertFalse(got["failed"][0])
        self.assertIn("No &lt;answer&gt;", got["failed"][1])
        self.assertEqual(got["failed"][2:], [False, ""])
        self.assertTrue(got["closed"])
        self.assertEqual(got["states"], ["added Café Owl", ""])       # the name of the list, not of the answer
        self.assertEqual(got["toasts"], [["Added as the last backup of Café Owl.", "", "ok"]])
        self.assertIn("channels", got["dropped"])

    def test_backup_is_sent_once_whatever_is_done_meanwhile(self):
        # (what is done while the request is out, the channel that is chosen after it failed)
        for name, meanwhile, after in (("another channel", 'list.on.change({ target: { value: "7" } });', 7),
                                       ("a search that finds it", 'find.value = "cafe"; find.on.input();', 8),
                                       ("a search that hides it", 'find.value = "raccoon"; find.on.input();', None)):
            for answer in ("resolve({})", 'reject(new Error("no answer"))'):
                with self.subTest(name, answer=answer):
                    got = self.run_js(self.SHOWN + """
backupDialog(S.grid.rows[0]); const m = modals[0]; asked.pop().resolve({ channels: %s }); await settle();
const list = m.el.querySelector("#gdTargets"), find = m.el.querySelector("#gdFind"), button = m.el.querySelector(".btn-primary");
const send = async () => { m.el.on.submit({ preventDefault() {} }); await settle(); };
list.on.change({ target: { value: "8" } }); await send();
%s const off = button.disabled; await send(); const sent = asked.map((a) => a.p);
asked.splice(0)[0].%s; await settle(); const closed = !!m.closed, then = button.disabled;
if (!closed) await send();
return { off, sent, closed, then, again: asked.map((a) => a.p), toasts, state: states()[0][0], problem: m.el.querySelector(".gd-problem").innerHTML };""" % (
                        json.dumps(self.TARGETS), meanwhile, answer))
                    self.assertEqual((got["off"], got["sent"]), (True, [8]))
                    self.assertEqual(got["closed"], answer.startswith("resolve"))
                    if got["closed"]:
                        self.assertEqual((got["state"], got["toasts"]), ("added Café Owl", [["Added as the last backup of Café Owl.", "", "ok"]]))
                    else:
                        self.assertEqual((got["then"], got["again"]), (after is None, [after] if after else []))
                        self.assertNotIn("Cannot read", got["problem"])

    XMLTV = {"mode": "xmltv", "station_id": "", "xmltv_id": "cats.us", "xmltv_provider": "p1"}
    STATION = {"mode": "gracenote", "station_id": "111", "xmltv_id": "", "xmltv_provider": ""}
    OPTIONS = {"name": "Raccoon TV", "event": False, "choices": [{"label": "Provider guide", "guide": XMLTV}, {"label": "Gracenote: Cats", "guide": STATION}],
               "lineups": [{"id": "main", "name": "Main", "guide": "gracenote", "default": True}, {"id": "two", "name": "Two", "guide": "xmltv", "default": False}]}
    ADD = SHOWN + """
addDialog(S.grid.rows[0]); const m = modals[0], options = %s, opened = asked.map((a) => [a.name, a.p]); asked.pop().resolve(options); await settle();
const el = (s) => m.el.querySelector(s), send = () => m.el.on.submit({ preventDefault() {} }), note = () => el("#gdNote").textContent, problem = () => el(".gd-problem").innerHTML;
const fail = async (status, message, body) => { asked.pop().reject(Object.assign(new Error(message), { status, body })); await settle(); };
""" % json.dumps(OPTIONS)

    def test_add_channel(self):
        got = self.run_js(self.ADD + """
const out = { opened, first: [el("#gdName").value, el("#gdLineup").value, el("#gdGuide").value], notes: [note()] };
el("#gdGuide").value = "1"; m.el.on.change(); out.notes.push(note());
el("#gdLineup").value = "two"; m.el.on.change(); out.notes.push(note());
el("#gdName").value = "  My Raccoons "; send(); send(); await settle(); out.sent = asked.map((a) => [a.name, a.p]);
asked.pop().resolve({ id: 9, name: "x" }); await settle();
return { ...out, closed: m.closed, state: S.grid.rows[0], toasts, dropped };""")
        self.assertEqual(got["opened"], [["guideAddOptions", {"provider": "p1", "stream_id": "1"}]])
        self.assertEqual(got["first"], ["Raccoon TV", "main", "0"])
        self.assertEqual(["XMLTV" in got["notes"][0], got["notes"][1], "Gracenote" in got["notes"][2]], [True, "", True])
        self.assertEqual(got["sent"], [["guideAdd", {"provider": "p1", "stream_id": "1", "name": "My Raccoons", "lineup": "two", "guide": self.STATION}]])
        self.assertTrue(got["closed"])
        self.assertEqual([got["state"][k] for k in ("state", "channel_id", "channel_name")], ["added", 9, "My Raccoons"])
        self.assertEqual(got["toasts"][0][0], "Added My Raccoons.")
        self.assertIn("channels", got["dropped"])

    def test_add_is_sent_once_whatever_is_done_meanwhile(self):
        got = self.run_js(self.ADD + """
const change = async () => { el("#gdName").value += "x"; el("#gdGuide").value = "1"; el("#gdLineup").value = "two"; m.el.on.change(); send(); await settle(); return [el(".btn-primary").disabled, asked.map((a) => a.name)]; };
send(); await settle(); const out = [await change()];
await fail(400, "unknown lineup, or it is switched off"); out.push(await change());         // while the choices are asked for again
return out;""")
        self.assertEqual(got, [[True, ["guideAdd"]], [True, ["guideAddOptions"]]])

    def test_add_when_the_guide_choices_changed(self):
        got = self.run_js(self.ADD + """
el("#gdName").value = "My Raccoons"; el("#gdLineup").value = "two"; send(); await settle();
await fail(400, "this guide is not one of the stream's choices (any more)");
const again = asked.map((a) => a.name); asked.pop().resolve({ ...options, choices: options.choices.slice(1) }); await settle();
const out = { again, closed: !!m.closed, typed: [el("#gdName").value, el("#gdLineup").value, el("#gdGuide").value], problem: problem(), note: note() };
send(); await settle(); out.guide = asked.pop().p.guide; return out;""")
        self.assertEqual((got["again"], got["closed"], got["typed"]), (["guideAddOptions"], False, ["My Raccoons", "two", "0"]))
        self.assertIn("The guide choices changed.", got["problem"])
        self.assertIn("Gracenote", got["note"])
        self.assertEqual(got["guide"], self.STATION)

    def test_add_when_something_else_is_refused(self):
        got = self.run_js(self.ADD + """
el("#gdName").value = "My Raccoons"; el("#gdGuide").value = "1"; el("#gdLineup").value = "two"; send(); await settle();
await fail(400, "unknown lineup, or it is switched off");
asked.pop().resolve({ ...options, lineups: options.lineups.slice(0, 1) }); await settle();
const out = [problem(), el("#gdName").value, el("#gdLineup").value, el("#gdGuide").value];
send(); await settle(); await fail(0, "Could not reach the coax server."); return [...out, problem(), !!m.closed, asked.length, toasts];""")
        self.assertIn("Unknown lineup, or it is switched off", got[0])
        self.assertEqual(got[1:4], ["My Raccoons", "main", "1"])
        self.assertIn("Could not reach the coax server.", got[4])
        self.assertEqual(got[5:], [False, 0, []])

    def test_add_a_stream_that_is_on_a_channel(self):
        for state, text in (("added", "It is on Owl TV."), ("off", "It is on Owl TV, which is turned off.")):
            with self.subTest(state):
                got = self.run_js(self.ADD + """
send(); await settle(); await fail(409, "this stream is already on a channel", { channel_id: 5, channel_name: "Owl TV", state: %s });
return { closed: m.closed, states: states()[0], toasts };""" % json.dumps(state))
                self.assertEqual(got, {"closed": True, "states": [state + " Owl TV", ""], "toasts": [["This stream was added already", text]]})

    def test_an_answer_after_the_dialog_is_closed(self):
        got = self.run_js(self.ADD + """
send(); await settle(); m.close(); await fail(400, "late"); const out = [asked.length, toasts.length];
addDialog(S.grid.rows[0]); modals[1].close(); asked.pop().resolve(options); await settle(); out.push(modals[1].el.els["#gdName"] === undefined);
addDialog(S.grid.rows[0]); asked.pop().resolve(options); await settle(); modals[2].el.on.submit({ preventDefault() {} }); await settle();
modals[2].close(); asked.pop().resolve({ id: 9 }); await settle(); out.push(states()[0][0]);       // it was added all the same
addDialog(S.grid.rows[1]); unmount(); out.push(modals[3].closed); asked.pop().resolve(options); await settle(); return out;""")
        self.assertEqual(got, [0, 1, True, "added Raccoon TV", True])

    def test_turn_on(self):
        got = self.run_js(self.SHOWN + """
updateRow("s:p1/1", { state: "off", channel_id: 7, channel_name: "Owl TV" }); dropped.length = 0;
const button = fake({ dataset: { action: "on" }, closest: (s) => (s === "[data-key]" ? inPage[0] : null) }), out = [];
act(button); out.push(button.disabled, asked.map((a) => [a.name, a.p, ...a.more]));
asked.pop().reject(new Error("no answer")); await settle(); out.push(button.disabled, states()[0][0], toasts.pop());
act(button); asked.pop().resolve({ name: "http://host.example/someuser/somepass" }); await settle();
return [...out, states(), toasts, dropped];""")
        on = "added Owl TV"
        self.assertEqual(got, [True, [["updateChannel", 7, {"enabled": True}]], False, "off Owl TV", ["Could not turn on Owl TV", "no answer"],
                               [[on, ""], [on], ["", on], [on]], [["Turned on Owl TV.", "", "ok"]], ["channels"]])

    def test_turn_on_is_sent_once_from_every_place(self):
        # A row that is drawn anew has a new button, and the channel has one in every place and for each of its streams.
        got = self.run_js(self.SHOWN + """
for (const key of ["s:p1/1", "s:p1/2"]) updateRow(key, { state: "off", channel_id: 7, channel_name: "Owl TV" });
const press = (at) => act(fake({ dataset: { action: "on" }, closest: (s) => (s === "[data-key]" ? inPage[at] : null) }));
const all = async () => { for (const at of [0, 0, 1, 2, 3]) press(at); await settle(); return asked.map((a) => [a.name, a.p]); };
const out = [await all()]; asked.splice(0)[0].reject(new Error("no answer")); await settle();
out.push(await all()); return out;""")
        self.assertEqual(got, [[["updateChannel", 7]]] * 2)

    def test_turn_on_changes_every_stream_of_the_channel(self):
        for other, channel, after in (("off", 7, "added"), ("off", 8, "off"), ("added", 7, "added")):
            with self.subTest(other=other, channel=channel):
                got = self.run_js(self.SHOWN + """
const set = (key, state, channel_id) => updateRow(key, { state, channel_id, channel_name: "Owl TV" });
set("s:p1/1", "off", 7); set("s:p1/2", %s, %d); for (const k in drawn) delete drawn[k];
turnOn(S.grid.rows[0]); asked.pop().resolve({}); await settle();
return [states(), (drawn.other || []).map((h) => h.includes("turned off")), toasts.length];""" % (json.dumps(other), channel))
                on, then = "added Owl TV", after + " Owl TV"
                self.assertEqual(got, [[[on, then], [on], [then, on], [on]], [False] if other != after else [], 1])

    def test_turn_on_answered_after_the_page_is_left(self):
        got = self.run_js(self.SHOWN + """
updateRow("s:p1/1", { state: "off", channel_id: 7, channel_name: "Owl TV" }); dropped.length = 0;
turnOn(S.grid.rows[0]); unmount(); asked.pop().resolve({}); await settle(); return [dropped, toasts];""")
        self.assertEqual(got, [["channels"], [["Turned on Owl TV.", "", "ok"]]])

    def test_details(self):
        got = self.run_js("""
kept.q = "typed, not asked yet"; S.grid = { values: { q: "cat", source: "provider:p1", hours: 3, start: 1 }, rows: [] };
const bad = '<img onerror="x">', program = { start: %d, stop: %d, title: "Cat Courtroom", subtitle: "Pilot" };
const a = { ...%s, title: bad, subtitle: bad, desc: bad, image: "https://pictures.example/a.png" }, out = {};
watchDialog("s:p1/1", program); const m = modals[0]; out.asked = asked.find((x) => x.name === "guideAiring").p; out.before = shownIn(m);
asked.pop().resolve(a); await settle(); out.html = shownIn(m); out.title = m.options.title; out.kept = S.details === a;
m.close(); out.gone = S.details;
for (const image of ["", "javascript:alert(1)", "data:image/svg+xml,x"]) { watchDialog("s:p1/1", program); asked.pop().resolve({ ...a, image }); await settle(); (out.images ??= []).push(/<img src/.test(shownIn(modals.at(-1)))); }
for (const status of [404, 500]) { watchDialog("s:p1/1", program); asked.pop().reject(Object.assign(new Error("why"), { status })); await settle(); (out.failed ??= []).push(modals.at(-1).body.els['[data-part="more"]'].innerHTML); }
watchDialog("s:p1/1", program); modals.at(-1).close(); asked.pop().resolve(a); await settle(); out.late = S.details;
return out;""" % (THREE, SIX, json.dumps(self.airing(yours=1, providers=25))))
        self.assertEqual({k: got["asked"][k] for k in ("row", "start", "q", "source")}, {"row": "s:p1/1", "start": THREE, "q": "cat", "source": "provider:p1"})
        for html in (got["before"], got["html"]):
            self.assertIn("3:00 PM to 6:00 PM", html)
        self.assertIn("Pilot", got["before"])
        self.assertEqual(got["title"], "Watch")
        self.assertIn('<h3 class="gd-w-title">&lt;img onerror=&quot;x&quot;&gt;</h3>', got["html"])
        self.assertNotIn("<img onerror", got["html"])
        self.assertIn('<img src="https://pictures.example/a.png"', got["html"])
        self.assertIn("Stream 24", got["html"])
        self.assertEqual((got["kept"], got["gone"], got["late"], got["images"]), (True, None, None, [False] * 3))
        self.assertIn("This program is no longer in the guide.", got["failed"][0])
        self.assertNotIn("Try again", got["failed"][0])
        self.assertRegex(got["failed"][1], r"(?s)Why.*Try again")

    # ---- watch
    FEEDS = [{"index": 0, "label": "Default", "detail": "Ch 206 Gracenote", "kind": "dvr", "provider": "", "stream_id": "",
              "device": "HDHR", "number": "206", "one_line": True},
             {"index": 1, "label": "One", "detail": "Raccoon TV · HD", "kind": "stream", "provider": "p1", "stream_id": "1",
              "device": "", "number": "", "one_line": False}]
    INFO = {"name": "Raccoon Network HD", "logo": "", "line": "coax · News", "feeds": FEEDS}
    # A player that says what it is told. `state` is what it plays.
    FAKE_PLAYER = """
const plays = [], stops = []; let destroyed = 0, made = 0, state = "idle", opened = [];
globalThis.window = { open: (...a) => opened.push(a) };
createPlayer = () => { made++; return { el: fake(), play(p) { plays.push(p); state = "loading"; return Promise.resolve(); },
  stop() { stops.push(1); state = "ended"; return Promise.resolve(); }, destroy() { destroyed++; state = "ended"; return Promise.resolve(); },
  fullscreen() {}, onState() {}, stats: () => ({ how: "Repackaged for the browser by coax", width: 1280, height: 720, fps: 59.94, video: "h264", audio: true, kbps: 5200, buffer: 8.2, dropped: 3 }),
  get state() { return state; } }; };
const click = (m, sel, data) => m.el.on.click({ target: { closest: (s) => (s === sel ? fake({ dataset: data }) : null) } });
const parts = {}, rootClasses = new Set(); root = fake({ querySelector: (s) => parts[s] ??= fake({ style: { setProperty() {} } }),
  classList: { add: (c) => rootClasses.add(c), remove: (c) => rootClasses.delete(c), toggle: (c, on) => (on ? rootClasses.add(c) : rootClasses.delete(c)), contains: (c) => rootClasses.has(c) } });
const part = (m, name) => m.body.els[`[data-part="${name}"]`].innerHTML;
const answer = (name, value) => asked.find((a) => a.name === name && !a.done && (a.done = true)).resolve(value);
"""

    def test_watch_play_button_per_row_kind(self):
        show = program(THREE, SIX)
        cases = []
        for kind, extra in (("coax", {}), ("dvr", {"key": "d:HDHR/5"}), ("stream", {"key": "s:p1/1", "provider": "p1", "stream_id": "1"})):
            for plays in (True, False):
                r = row(show, kind=kind, plays=plays, **extra)
                place = {k: v for k, v in r.items() if k != "programs"}
                airing = {**show, "row": r["key"], "desc": "", "image": "", "counts": {"yours": 1, "dvr": 0, "providers": 0},
                          "places": {"yours": [place], "dvr": [], "providers": []}}
                cases.append((kind, plays, r, airing))
        got = self.run_js("return %s.map(([kind, plays, r, a]) => [rowHtml(r, %d, %d), nowNextHtml(r, %d), airingHtml(a)]);" % (
            json.dumps(cases), THREE, SIX, THREE))
        for (kind, plays, _r, _a), htmls in zip(cases, got):
            for where, html in zip(("grid", "now and next", "airing"), htmls):
                with self.subTest(kind=kind, plays=plays, where=where):
                    buttons = re.findall(r"<button [^>]*data-watch[^>]*>", html)
                    self.assertEqual(len(buttons), 1 if plays else 0)
                    if plays:
                        self.assertIn('aria-label="Watch 206 Raccoon Network HD"', buttons[0])
                        self.assertEqual('tabindex="-1"' in buttons[0], where == "grid")       # the grid has one Tab stop
        # The button opens the dialog for its row and plays.
        got = self.run_js(self.FAKE_PLAYER + """
const r = %s; S.grid = { values: {}, rows: [r], total: 1, end: true };
const button = fake({ dataset: { watch: "" } }); button.closest = (s) => (s === "button" ? button : s === "[data-key]" ? { dataset: { key: "c:1" } } : null);
onClick({ target: button }); answer("guideWatch", %s); await settle();
return [S.watch.key, asked.map((a) => a.name), plays];""" % (json.dumps(row(show, plays=True)), json.dumps(self.INFO)))
        self.assertEqual(got, ["c:1", ["guideWatch", "guideAiring"], [{"row": "c:1", "feed": {"device": "HDHR", "number": "206"}, "provider": "One"}]])

    def test_watch_dialog_has_every_part_in_order(self):
        on = program(THREE, SIX, "Cat Courtroom", "The Missing Tuna")
        got = self.run_js(self.FAKE_PLAYER + """
const r = %s, other = { ...r, key: "c:2", programs: [] };
S.grid = { values: {}, rows: [other, r, { ...other, key: "c:3" }], total: 498, end: true };
watchDialog("c:1"); const m = modals.at(-1);
const airing = asked.find((a) => a.name === "guideAiring").p;
answer("guideWatch", %s); answer("guideAiring", { ...r.programs[0], desc: "", image: "", counts: { yours: 0, dvr: 0, providers: 0 }, places: { yours: [], dvr: [], providers: [] } });
await settle();
return { title: m.options.title, body: m.options.body, airing, watch: asked[0].p, plays,
  parts: Object.fromEntries(["steps", "head", "now", "feeds", "buttons", "more"].map((n) => [n, part(m, n)])) };""" % (
            json.dumps(row(on, plays=True)), json.dumps(self.INFO)))
        self.assertEqual(got["title"], "Watch")
        # DOM order (tab order): steps, player block, side parts, more — the wide layout's visual order.
        self.assertRegex(got["body"], r'(?s)data-part="steps".*data-slot.*data-how.*>Stats</button>.*data-panel'
                                      r'.*data-part="head".*data-part="now".*data-part="feeds".*data-part="buttons".*data-part="more"')
        parts = got["parts"]
        self.assertRegex(parts["steps"], r"(?s)data-step=\"-1\".*Prev.*2 of 498.*data-step=\"1\".*Next")
        self.assertRegex(parts["head"], r"(?s)Raccoon Network HD.*coax · News")
        self.assertRegex(parts["now"], r"(?s)Live now.*Cat Courtroom.*3:00 PM to 6:00 PM.*The Missing Tuna")
        self.assertRegex(parts["feeds"], r"(?s)<h4>Feeds</h4>.*Default.*Ch 206 Gracenote.*While this plays, a TV or recording on "
                                         r"another channel of One may not get a line\..*One.*Raccoon TV · HD")
        self.assertEqual(re.findall(r">(?:<svg.*?</svg>)?([^<>]+)</(?:button|a)>", parts["buttons"]),
                         ["Play here", "Full screen", "Dock", "Open in new tab", "Open in VLC", "Close"])
        self.assertIn('href="/api/watch.m3u?row=c%3A1&amp;device=HDHR&amp;number=206" download', parts["buttons"])
        self.assertNotIn("disabled", parts["buttons"])
        self.assertEqual((got["watch"], got["airing"]["row"], got["airing"]["start"]), ("c:1", "c:1", THREE))
        self.assertEqual(got["plays"], [])          # a program opens the dialog without playing

    def test_watch_dialog_for_a_program_later_and_a_row_without_a_guide_or_a_feed(self):
        got = self.run_js(self.FAKE_PLAYER + """
const r = %s; S.grid = { values: {}, rows: [r, { ...r, key: "c:2", how: "", programs: [] }], total: 2, end: true };
watchDialog("c:1", r.programs[1]); const later = modals.at(-1);
answer("guideWatch", %s); await settle();
watchDialog("c:2", null, { play: true }); const none = modals.at(-1);
answer("guideWatch", { name: "Gone", logo: "", line: "", feeds: [] }); await settle();
return [part(later, "now"), part(none, "now"), part(none, "feeds"), part(none, "buttons"), plays, asked.filter((a) => a.name === "guideAiring").length];""" % (
            json.dumps(row(program(THREE, SIX), program(SIX, SIX + HOUR, "Owl Hour"), plays=True)), json.dumps(self.INFO)))
        self.assertIn("Owl Hour", got[0])
        self.assertIn("6:00 PM to 7:00 PM", got[0])
        self.assertNotIn("Live now", got[0])
        self.assertIn("No guide", got[1])
        self.assertIn("There is nothing to play here.", got[2])
        self.assertEqual(re.findall(r"<(?:button|a) ", got[3]), ["<button "])
        self.assertIn(">Close</button>", got[3])
        self.assertEqual((got[4], got[5]), ([], 1))

    def test_watch_one_line_warning_only_under_a_feed_with_one_line(self):
        got = self.run_js("""
const feeds = %s, html = (f) => feedsHtml({ key: "c:1", feed: 0, info: { feeds: f } });
return [html(feeds), html(feeds.map((f) => ({ ...f, one_line: false }))), html([{ ...feeds[1], one_line: true }])];""" % json.dumps(self.FEEDS))
        text = "a TV or recording on another channel of"
        self.assertEqual([h.count(text) for h in got], [1, 0, 1])
        self.assertRegex(got[0], r"(?s)Ch 206 Gracenote</span>.*?</button>\s*<p class=\"gd-note small\">While this plays, a TV or recording "
                                 r"on another channel of One may not get a line\.</p></li>")

    def test_watch_prev_and_next(self):
        got = self.run_js(self.FAKE_PLAYER + """
const rows = ["c:1", "c:2", "c:3"].map((key) => ({ ...%s, key }));
S.grid = { values: {}, rows, total: 498, end: true };
const info = (name) => ({ ...%s, name });
watchDialog("c:2"); const m = modals.at(-1); answer("guideWatch", info("Two")); await settle();
const out = [part(m, "steps")];
click(m, "[data-step]", { step: "1" }); answer("guideWatch", info("Three")); await settle();
out.push([S.watch.key, part(m, "steps"), plays.length]);
click(m, "[data-do]", { do: "play" }); await settle();
out.push([plays.at(-1).row, modals.length]);
// Something plays: Prev stops it and plays the row before.
click(m, "[data-step]", { step: "-1" }); out.push([stops.length, plays.length]);
answer("guideWatch", info("Two")); await settle();
out.push([S.watch.key, plays.at(-1).row, plays.length, made, modals.length, part(m, "head")]);
click(m, "[data-step]", { step: "-1" }); answer("guideWatch", info("One")); await settle();
out.push(part(m, "steps"));
return out;""" % (json.dumps(row(program(THREE, SIX), plays=True)), json.dumps(self.INFO)))
        self.assertRegex(got[0], r"(?s)data-step=\"-1\" >.*2 of 498.*data-step=\"1\" >")
        key, steps, plays = got[1]
        self.assertEqual((key, plays), ("c:3", 0))           # nothing played, so nothing plays
        self.assertRegex(steps, r"(?s)3 of 498.*data-step=\"1\" disabled")        # the last row loaded
        self.assertEqual(got[2], ["c:3", 1])
        self.assertEqual(got[3], [1, 1])
        self.assertEqual(got[4][:5], ["c:2", "c:2", 2, 1, 1])
        self.assertIn("Two", got[4][5])
        self.assertRegex(got[5], r"(?s)data-step=\"-1\" disabled.*1 of 498")

    def test_watch_dock_keeps_one_player_and_one_fetch(self):
        # The real player, with a fake browser: moving it between the dialog and the dock, drawing the grid again and changing a
        # filter never make a second <video> or a second watch.
        got = self.run_js(self.FAKE_PLAYER + """
const real = (() => { %s; return createPlayer; })();
createPlayer = () => { made++; return real(); };
const fetched = [];
document.createElement = (tag) => fake({ tagName: tag, play: () => Promise.resolve(), load() {}, removeAttribute() {} });
globalThis.fetch = (url) => { fetched.push(url); return new Promise(() => {}); };
globalThis.MediaSource = class { constructor() { this.on = {}; setImmediate(() => this.on.sourceopen?.()); } addEventListener(t, f) { this.on[t] = f; } };
URL.createObjectURL = () => "blob:fake";
const r = %s; S.grid = { values: {}, rows: [r], total: 1, end: true, start: %d, stop: %d };
watchDialog("c:1", null, { play: true }); const m = modals.at(-1); answer("guideWatch", %s); await settle();
const el = S.player.el, out = [m.body.els["[data-slot]"].kids.includes(el), S.player.state];
renderBody(); load(); click(m, "[data-do]", { do: "dock" }); await settle();
const dock = parts["#gdDock"];
out.push([m.closed, dock.hidden, dock.els["[data-slot]"].kids.includes(el), S.player.el === el, S.player.state]);
renderBody();
onClick({ target: { closest: () => ({ dataset: { dock: "open" } }) } }); answer("guideWatch", %s); await settle();
const back = modals.at(-1);
out.push([back !== m, back.body.els["[data-slot]"].kids.includes(el), dock.hidden, S.player.el === el, S.player.state]);
return [out, made, fetched.filter((u) => u.startsWith("/api/watch?")).length, fetched.filter((u) => /stop$/.test(u)).length];""" % (
            plain(read("pages", "watch.js")), json.dumps(row(program(THREE, SIX), plays=True)), THREE, SIX,
            json.dumps(self.INFO), json.dumps(self.INFO)))
        out, made, watches, stops = got
        self.assertEqual(out, [True, "loading", [True, False, True, True, "loading"], [True, True, True, True, "loading"]])
        self.assertEqual((made, watches, stops), (1, 1, 0))

    def test_watch_closing_and_leaving_stop_the_player(self):
        got = self.run_js(self.FAKE_PLAYER + """
const r = %s; S.grid = { values: {}, rows: [r], total: 1, end: true };
const open = async () => { watchDialog("c:1", null, { play: true }); answer("guideWatch", %s); await settle(); return modals.at(-1); };
const out = [];
let m = await open(); m.close(); out.push([stops.length, S.playerAt, S.playing]);
m = await open(); click(m, "[data-do]", { do: "dock" }); out.push([stops.length, S.playerAt, m.closed]);
onClick({ target: { closest: () => ({ dataset: { dock: "close" } }) } }); out.push([stops.length, S.playerAt, parts["#gdDock"].hidden]);
m = await open(); click(m, "[data-do]", { do: "tab" }); out.push([stops.length, opened]);
m = await open(); click(m, "[data-do]", { do: "dock" }); unmount();
out.push([destroyed, made, S]);
return out;""" % (json.dumps(row(program(THREE, SIX), plays=True)), json.dumps(self.INFO)))
        self.assertEqual(got[0], [1, None, None])
        self.assertEqual(got[1], [1, "dock", True])          # the dock plays on
        self.assertEqual(got[2], [2, None, True])
        self.assertEqual(got[3], [3, [["#/watch/c%3A1?device=HDHR&number=206", "_blank"]]])
        self.assertEqual(got[4], [1, 1, None])

    def test_watch_a_program_of_the_docked_row_leaves_the_dock_alone(self):
        # Reading the details of what plays in the dock does not take the player, and closing them does not stop it.
        got = self.run_js(self.FAKE_PLAYER + """
const r = %s; S.grid = { values: {}, rows: [r, { ...r, key: "c:2" }], total: 2, end: true };
watchDialog("c:1", null, { play: true }); let m = modals.at(-1); answer("guideWatch", %s); await settle();
click(m, "[data-do]", { do: "dock" });
const el = S.player.el, out = [];
for (const how of ["close", "next"]) {
  watchDialog("c:1", r.programs[0]); m = modals.at(-1); answer("guideWatch", %s); await settle();
  out.push([S.playerAt, (m.body.els["[data-slot]"]?.kids || []).length]);
  if (how === "close") m.close(); else { click(m, "[data-step]", { step: "1" }); answer("guideWatch", %s); await settle(); m.close(); }
  out.push([S.playerAt, stops.length, plays.length, parts["#gdDock"].hidden, parts["#gdDock"].els["[data-slot]"].kids.includes(el)]);
}
// The dock's Open takes it back into the dialog.
onClick({ target: { closest: () => ({ dataset: { dock: "open" } }) } }); answer("guideWatch", %s); await settle();
out.push([S.playerAt === S.watch, stops.length, plays.length]);
return out;""" % ((json.dumps(row(program(THREE, SIX), plays=True)),) + (json.dumps(self.INFO),) * 4))
        self.assertEqual(got, [["dock", 0], ["dock", 0, 1, False, True], ["dock", 0], ["dock", 0, 1, False, True], [True, 0, 1]])

    def test_watch_two_quick_nexts_while_playing_play_the_last_row(self):
        got = self.run_js(self.FAKE_PLAYER + """
const rows = ["c:1", "c:2", "c:3"].map((key) => ({ ...%s, key }));
S.grid = { values: {}, rows, total: 3, end: true };
watchDialog("c:1", null, { play: true }); const m = modals.at(-1); answer("guideWatch", %s); await settle();
click(m, "[data-step]", { step: "1" }); click(m, "[data-step]", { step: "1" });
for (const a of asked.filter((x) => x.name === "guideWatch" && !x.done)) { a.done = true; a.resolve(%s); }
await settle();
return [S.watch.key, plays.map((p) => p.row)];""" % (json.dumps(row(program(THREE, SIX), plays=True)), json.dumps(self.INFO), json.dumps(self.INFO)))
        self.assertEqual(got, ["c:3", ["c:1", "c:3"]])

    def test_watch_the_page_makes_room_for_the_dock(self):
        got = self.run_js(self.FAKE_PLAYER + """
const r = %s; S.grid = { values: {}, rows: [r], total: 1, end: true };
watchDialog("c:1", null, { play: true }); const m = modals.at(-1); answer("guideWatch", %s); await settle();
const out = [rootClasses.has("gd-docked")];
click(m, "[data-do]", { do: "dock" }); out.push(rootClasses.has("gd-docked"));
onClick({ target: { closest: () => ({ dataset: { dock: "open" } }) } }); answer("guideWatch", %s); await settle(); out.push(rootClasses.has("gd-docked"));
click(modals.at(-1), "[data-do]", { do: "dock" }); out.push(rootClasses.has("gd-docked"));
onClick({ target: { closest: () => ({ dataset: { dock: "close" } }) } }); out.push(rootClasses.has("gd-docked"));
return out;""" % (json.dumps(row(program(THREE, SIX), plays=True)), json.dumps(self.INFO), json.dumps(self.INFO)))
        self.assertEqual(got, [False, True, False, True, False])
        css = read("app.css")
        self.assertRegex(css, r"(?s)@media \(max-width: 600px\) \{[^@]*\.gd-docked \{ padding-bottom: [^}]+\}")
        self.assertRegex(css, r"(?m)^\.gd-docked \{ padding-bottom: calc\(360px")      # beside the sidebar too (601 to 900 px and wider): the floating dock must not cover the page's last buttons

    def test_watch_stats(self):
        got = self.run_js(self.FAKE_PLAYER + """
const r = %s; S.grid = { values: {}, rows: [r], total: 1, end: true };
watchDialog("c:1", null, { play: true }); const m = modals.at(-1); answer("guideWatch", %s); await settle();
click(m, "[data-stats]", {});
return [m.body.els["[data-how]"].textContent, m.body.els["[data-panel]"].hidden, m.body.els["[data-panel]"].innerHTML];""" % (
            json.dumps(row(program(THREE, SIX), plays=True)), json.dumps(self.INFO)))
        self.assertEqual(got[:2], ["Repackaged for the browser by coax", False])
        text = re.sub(r"<[^>]+>", " ", got[2])
        for shown in ("Resolution", "1280 × 720", "59.94 fps", "H.264", "5,200 kb/s", "8.2 s", "Dropped frames"):
            self.assertIn(shown, text)

    # ---- safety
    def test_text_is_escaped(self):
        bad = '<img onerror="x">\''
        show = program(THREE, SIX, bad, bad)
        evil = {**ROW, "key": bad, "name": bad, "number": bad, "source_name": bad, "group": bad, "logo": "https://h.example/" + bad}
        airing = {**show, "desc": bad, "image": bad, "counts": {"yours": 30, "dvr": 0, "providers": 0},
                  "places": {"yours": [evil], "dvr": [], "providers": []}}
        for function, args in (("cellHtml", (show, THREE, SIX)), ("rowHtml", ({**evil, "programs": [show]}, THREE, SIX)),
                               ("nowNextHtml", ({**evil, "programs": [show]}, THREE)), ("airingHtml", (airing,))):
            with self.subTest(function):
                html = self.html(function, *args)
                self.assertNotIn("<img onerror", html)
                self.assertNotIn('onerror="', html)
                self.assertIn("&lt;img onerror=&quot;x&quot;&gt;&#39;", html)
        got = self.run_js("""
const bad = %s;
S.info = { ...S.info, dvr_sources: [{ id: bad, name: bad }], providers: [{ id: bad, name: bad }], collections: [bad],
  has: { favorites: true, qualities: ["hd"] }, ages: [{ id: bad, name: bad, read_at: null, error: bad }] };
return filtersHtml() + [true, false].map((matches) => { S.narrow = { matches }; return agesHtml(); }).join("");""" % json.dumps(bad))
        self.assertNotIn("<img onerror", got)

    # ---- the channel column
    def test_channel_width_clamped(self):
        self.assertEqual(self.run_js("return [channelWidth(100), channelWidth(999), channelWidth(250.6), channelWidth(NaN)];"),
                         [160, 480, 251, 236])

    def test_overlapping_programs_end_the_first_highlight_at_the_second_start(self):
        programs = [program(THREE, THREE + HOUR), program(THREE + HALF, SIX, "Sports")]
        html = self.html("rowHtml", row(*programs), THREE, SIX)
        self.assertEqual(re.findall(r'data-stop="(\d+)"', html), [str(THREE + HALF), str(SIX)])

    def test_last_channel_after_an_unsuccessful_tune(self):
        html = self.run_js("""
S.grid = { start: %d, stop: %d, rows: %s };
S.lastChannel = "c:1";
return quickHtml({ key: "c:2" });
""" % (THREE, SIX, json.dumps([row(plays=True), row(key="c:2", plays=True)])))
        self.assertIn('Last channel</div><button data-tune="c:1"', html)

    def test_channel_width_read(self):
        for stored, expected in (("300", 300), ("abc", 236), ("9999", 480), (None, 236)):
            with self.subTest(stored=stored):
                store = self.STORE + ("" if stored is None else 'stored["coax.guide.channelWidth"] = %s;\n' % json.dumps(stored))
                self.assertEqual(self.run_js("return readChannelWidth();", store=store), expected)
        failing = "globalThis.localStorage = { getItem() { throw new Error('denied'); } };\nconst stored = {};\n"
        self.assertEqual(self.run_js("return readChannelWidth();", store=failing), 236)
        self.assertEqual(self.run_js("return readChannelWidth(320);", store=failing), 320)

    def test_channel_width_saved(self):
        got = self.run_js("""
root = { querySelector: () => null, querySelectorAll: () => [] };
setChannelWidth(300.2);
return [S.channelWidth, stored["coax.guide.channelWidth"]];""")
        self.assertEqual(got, [300, "300"])

    def test_channel_width_keys(self):
        self.assertEqual(self.run_js("""return [nextWidth(236, "ArrowRight"), nextWidth(236, "ArrowLeft"), nextWidth(470, "ArrowRight"),
  nextWidth(300, "Home"), nextWidth(300, "End"), nextWidth(300, "Enter")];"""), [252, 220, 480, 160, 480, None])

    def test_gone_quality_dropped(self):
        got = self.run_js("""
S.info.has = { qualities: ["hd"] };
kept.quality = "4k";
dropGoneFilters();
const gone = kept.quality;
kept.quality = "hd";
dropGoneFilters();
return [gone, kept.quality, query().quality];""")
        self.assertEqual(got, ["", "hd", "hd"])

    def test_filters_without_data_are_not_drawn(self):
        self.assertEqual(self.run_js("return filtersHtml();").strip(), "")
        got = self.run_js("""
S.info = { ...S.info, dvr_sources: [{ id: "HDHR", name: "Tuner" }], providers: [{ id: "p1", name: "One" }], has: { favorites: false, qualities: ["4k", "hd"] } };
return filtersHtml();""")
        self.assertRegex(got, r'(?s)<optgroup label="Channels DVR"><option value="dvr:HDHR".*<optgroup label="Providers"><option value="provider:p1"')
        self.assertRegex(got, r'(?s)<select[^>]*data-filter="quality"[^>]*>\s*<option value="">Any quality</option>'
                              r'<option value="4k" >4K</option><option value="hd" >HD or better</option></select>')
        self.assertNotIn("FHD", got)
        self.assertNotIn("Favorites", got)
        self.assertNotIn("collections", got)

    def ages(self, *ages, narrow=False, dvr=True):
        """(html, its text) of the line about the guides; ages are (name, seconds since it was read or None, error)."""
        html = self.run_js("S.narrow = { matches: %s }; Object.assign(S.info, { dvr: { configured: %s }, ages: %s }); return agesHtml();" % (
            json.dumps(narrow), json.dumps(dvr), json.dumps([{"id": n, "name": n, "error": error, "read_at": None if ago is None
                                                              else THREE + 600 - ago} for n, ago, error in ages])))
        return html, re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", html)).replace(" ,", ",").strip()

    def test_ages_line(self):
        html, text = self.ages(("One", HOUR, ""), ("Two", 2 * HOUR, "timed <out>"), ("Three", None, ""), dvr=False)
        self.assertIn("One 1 h ago Two 2 h ago, last read failed timed &lt;out&gt; Three not read yet", text)
        self.assertIn("Add your Channels DVR address in Settings to see its channels here.", text)
        # The error opens by key and touch too; a source without one has nothing to open.
        self.assertEqual(html.count("<details"), 1)
        self.assertRegex(html, r"(?s)<summary>(?:(?!</summary>).)*Two(?:(?!</summary>).)*</summary>.*timed &lt;out&gt;.*</details>")

    def test_ages_are_one_line_on_a_narrow_screen(self):
        def summary(*ages):
            html, _text = self.ages(*ages, narrow=True)
            self.assertEqual(html.count("<details"), 1)
            return re.sub(r"<[^>]+>", "", re.search(r"(?s)<summary>(.*?)</summary>", html).group(1)).strip()
        one, two, bad = ("One", 60, ""), ("Two", 5 * HOUR, ""), ("Bad", 2 * HOUR, "timed <out>")
        self.assertEqual(summary(one, bad, two), "Guides read 1 min to 5 h ago, 1 failed")
        self.assertEqual(summary(one, two), "Guides read 1 min to 5 h ago")
        self.assertEqual(summary(two), "Guides read 5 h ago")
        self.assertEqual(summary(("New", 5, ""), two), "Guides read just now to 5 h ago")
        self.assertEqual(summary(one, ("New", None, "")), "Guides read 1 min ago, 1 not read yet")
        self.assertEqual(summary(("New", None, "")), "Guides not read yet")
        self.assertEqual(summary(("New", None, "x"), ("Other", None, "y")), "Guides not read yet, 2 failed")
        html, text = self.ages(one, bad, narrow=True)
        self.assertIn("One 1 min ago Bad 2 h ago, last read failed: timed &lt;out&gt;", text)
        self.assertEqual(self.ages(narrow=True)[0], "")

    def test_a_viewer_can_watch_but_not_add(self):
        got = self.run_js("""
const stream = %s, out = {};
for (const role of ["viewer", "recorder", "manager", "admin"]) {
  document.body.dataset.role = role;
  S.info.dvr.configured = false;
  out[role] = [actionsOf(stream), playHtml(stream, true) !== "", agesHtml().includes("#/settings/outputs")];
}
return out;""" % json.dumps(row(kind="stream", plays=True)))
        for role in ("viewer", "recorder"):
            self.assertEqual(got[role], [[], True, False])
        for role in ("manager", "admin"):
            self.assertEqual(got[role], [["add", "backup"], True, True])

    def test_guide_route_no_longer_redirects(self):
        js = read("app.js")
        self.assertNotRegex(js, r'id === "guide"')
        self.assertRegex(js, r'\{ id: "channels",.*\n  \{ id: "guide", label: "Guide", icon: "guide", '
                             r'load: \(\) => import\("./pages/guide.js"\) \}')


if __name__ == "__main__":
    unittest.main()
