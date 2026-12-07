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
    def run_js(self, body, now=THREE + 600, tz="Asia/Tokyo"):
        """What `body` returns, with the page's functions in reach. The browser is in Tokyo, coax in New York."""
        script = """
globalThis.document = { addEventListener() {} };
const ui = (() => { %s; return { $, $$, esc, icon, fmtInt, fmtAgo, emptyState, checkHtml, skeletonRows }; })();
const { $, $$, esc, icon, fmtInt, fmtAgo, emptyState, checkHtml, skeletonRows } = ui;
const asked = [];
const api = {};
for (const name of ["guide", "guideGrid", "guideAirings"])
  api[name] = (p) => new Promise((resolve, reject) => asked.push({ name, p, resolve, reject }));
%s
Date.now = () => %d;
S = freshState();
S.narrow = { matches: false };
S.info = { zone: "America/New_York", dvr: { configured: true }, dvr_sources: [], providers: [], collections: [], has: {}, ages: [] };
(async () => { %s })().then((v) => console.log(JSON.stringify(v)), (e) => { console.error(e); process.exit(1); });
""" % (plain(read("ui.js")), plain(read("pages", "guide.js")), now * 1000, body)
        out = subprocess.run([NODE, "-e", script], capture_output=True, text=True, timeout=30, env={**os.environ, "TZ": tz})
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
        self.assertNotIn("Over", html)
        self.assertNotIn("Third", html)
        later = self.html("nowNextHtml", row(*shows), THREE + HOUR)      # a chosen time, not the time it is
        self.assertRegex(later, r"(?s)>4:00 PM<.*Second.*>Next<.*Third")
        self.assertNotIn(">Now<", later)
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
Object.assign(kept, { q: "  cat   court ", source: "provider:p1", collection: "Cats", favorites: true, hd: true, allGroups: true });
S.when = { day: "2026-12-07", time: "20:00" };
out.push(query());
kept.q = "c"; S.when = { start: 1796598000 };
out.push(query());
return out;""")
        self.assertEqual({k: v for k, v in got[0].items() if v}, {"hours": 3})
        self.assertEqual(got[1], {"q": "cat court", "source": "provider:p1", "collection": "Cats", "favorites": 1, "hd": 1,
                                  "all_groups": 1, "day": "2026-12-07", "time": "20:00", "hours": 3})
        self.assertEqual((got[2]["q"], got[2]["start"]), ("", 1796598000))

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

    def test_the_next_page_belongs_to_the_list_on_screen(self):
        got = self.run_js(self.QUIET + """
const rows = (n) => Array.from({ length: n }, (_, i) => ({ key: "r" + i }));
load(); asked.pop().resolve(grid(rows(50), 120)); await new Promise(setImmediate);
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
const els = {}; root = { querySelector: (s) => (s === ".gd-now" ? null : els[s] ??= { innerHTML: "", value: "", disabled: true }), querySelectorAll: () => [] };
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
  has: { favorites: true, hd: true }, ages: [{ id: bad, name: bad, read_at: null, error: bad }] };
return filtersHtml() + [true, false].map((matches) => { S.narrow = { matches }; return agesHtml(); }).join("");""" % json.dumps(bad))
        self.assertNotIn("<img onerror", got)

    def test_filters_without_data_are_not_drawn(self):
        self.assertEqual(self.run_js("return filtersHtml();").strip(), "")
        got = self.run_js("""
S.info = { ...S.info, dvr_sources: [{ id: "HDHR", name: "Tuner" }], providers: [{ id: "p1", name: "One" }], has: { favorites: false, hd: true } };
return filtersHtml();""")
        self.assertRegex(got, r'(?s)<optgroup label="Channels DVR"><option value="dvr:HDHR".*<optgroup label="Providers"><option value="provider:p1"')
        self.assertIn(">HD<", got)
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

    def test_guide_route_no_longer_redirects(self):
        js = read("app.js")
        self.assertNotRegex(js, r'id === "guide"')
        self.assertRegex(js, r'\{ id: "channels",.*\n  \{ id: "guide", label: "Guide", icon: "guide", '
                             r'load: \(\) => import\("./pages/guide.js"\) \}')


if __name__ == "__main__":
    unittest.main()
