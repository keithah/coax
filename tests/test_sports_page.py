"""The Sports page's own code, run in Node with the real ui.js and api.js and a fake fetch (skipped without Node)."""
import json
import os
import re
import shutil
import subprocess
import unittest

WEB = os.path.join(os.path.dirname(__file__), "..", "app", "web")
NODE = shutil.which("node") or ("/usr/local/bin/node" if os.path.exists("/usr/local/bin/node") else None)

NOW = 1796587200          # 3:00 PM in New York, Sunday 2026-12-06

GAME_NONE = {"key": "g2", "start": NOW + 7200, "stop": None, "title": "", "league": {"key": "l:efl", "name": "EFL Championship"},
             "teams": [{"key": "t:lee", "name": "Leeds", "logo": ""}, {"key": "t:sun", "name": "Sunderland", "logo": ""}],
             "badge": None, "sources": [], "guide": {"state": "no_source", "channel": None, "from": NOW - 79200, "by": "league"}}
GAME_FC = {"key": "g1", "start": NOW + 90000, "stop": NOW + 97200, "title": "Arsenal v. Bournemouth",
           "league": {"key": "l:epl", "name": "Premier League"}, "teams": [],
           "badge": "fastchannels",
           "sources": [{"provider": "FastChannels", "provider_kind": "fastchannels", "name": "Peacock 1", "why": "broadcaster Peacock"},
                       {"provider": "My IPTV", "provider_kind": "iptv", "name": "EPL 03", "why": "event slot"}],
           "guide": {"state": "in_guide", "channel": 6003, "from": NOW + 3600, "by": "team"},
           "watch": {"row": "s:fc/pea 1", "provider": "fc", "stream_id": "pea 1"}}
GAME_LIVE = {**GAME_FC, "key": "g3", "start": NOW - 1800, "stop": NOW + 3600, "guide": {"state": "over_limit", "channel": None, "from": NOW - 88200, "by": "league"}}
GAME_LIVE_TEAMS = {**GAME_LIVE, "key": "g4", "league": {"key": "l:efl", "name": "EFL Championship", "in_guide": True},
                   "teams": [{"key": "t:lee", "name": "Leeds", "logo": "", "in_guide": False}, {"key": "t:sun", "name": "Sunderland", "logo": "", "in_guide": True}]}
WATCH = "#/watch/s%3Afc%2Fpea%201?provider=fc&amp;stream_id=pea%201"
DAYS = [{"date": "2026-12-%02d" % (6 + i), "games": i} for i in range(14)]
SPORTS = [{"sport": "American Football", "pinned": False, "games": 2}, {"sport": "Unamerican Football", "pinned": True, "games": 12},
          {"sport": "Cricket", "pinned": False, "games": 0}]


def day(date, guide=False):
    return {"date": date, "sport": "Unamerican Football", "days": DAYS,
            "leagues": [{"key": "l:efl", "name": "EFL Championship", "country": "England", "kind": "league", "logo": "", "in_guide": guide, "games": [GAME_NONE, GAME_LIVE]}],
            "sports": SPORTS, "counter": {"used": 13 if guide else 12, "limit": 100}}


BROWSE = {"sport": "Unamerican Football", "countries": [
    {"country": "International", "leagues": [{"key": "l:ucl", "name": "Champions League", "kind": "cup", "in_guide": False, "games": 4, "teams": []}]},
    {"country": "England", "leagues": [{"key": "l:efl", "name": "EFL Championship", "kind": "league", "in_guide": False, "games": 10,
                                        "teams": [{"key": "t:lee", "name": "Leeds", "logo": "", "in_guide": True, "games": 3}]}]}]}
TEAM = {"team": {"key": "t:lee", "name": "Leeds", "sport": "Unamerican Football", "country": "England", "logo": ""}, "in_guide": True,
        "games": [GAME_NONE, GAME_FC]}
FOUND = {"leagues": [{"key": "l:efl", "name": "EFL Championship", "sport": "Unamerican Football", "country": "England", "kind": "league", "games": 10, "in_guide": False}],
         "teams": [{"key": "t:sun", "name": "Sunderland", "sport": "Unamerican Football", "country": "England",
                    "league_names": ["EFL Championship", "FA Cup"], "games": 4, "in_guide": False}]}
LEAGUE = {"league": {"key": "l:efl", "name": "EFL Championship", "sport": "Unamerican Football", "country": "England", "kind": "league", "logo": ""},
          "teams": [{"key": "t:lee", "name": "Leeds", "logo": "", "games": 3, "in_guide": True}], "in_guide": False, "games": [GAME_NONE]}
WWE_RAW = {**GAME_FC, "key": "g9", "title": "WWE Raw", "league": {"key": "l:wwe", "name": "WWE"}, "teams": []}
WWE = {"league": {"key": "l:wwe", "name": "WWE", "sport": "Combat", "country": "United States", "kind": "league", "logo": ""},
       "teams": [], "in_guide": False, "games": [WWE_RAW]}
REFUSED = ("Saturday 00:00 to Sunday 00:00 would have 63 game channels. coax allows 100 a day: Channels DVR lists only the "
           "first 750 channels of a source and syncs each change slowly, so hundreds of short-lived channels make the guide slow and unusable.")
ROUTES = {"GET /api/sports/day": day("2026-12-06"), "GET /api/sports/day?date=2026-12-06&sport=Unamerican%20Football": day("2026-12-06"),
          "GET /api/sports/day?date=2026-12-09&sport=Unamerican%20Football": day("2026-12-09"),
          "GET /api/sports/browse?sport=Unamerican%20Football": BROWSE, "GET /api/sports/team?key=t%3Alee": TEAM,
          "GET /api/sports/league?key=l%3Aefl": LEAGUE,
          "GET /api/sports/league?key=l%3Awwe": WWE,
          "GET /api/sports/search?q=sunder": FOUND, "GET /api/sports/search?q=zzz": {"leagues": [], "teams": []}}


def read(*path):
    with open(os.path.join(WEB, *path), encoding="utf-8") as f:
        return f.read()


def plain(source):
    """A module as plain script: without its imports and exports."""
    return re.sub(r"^export ", "", re.sub(r"^import .*?;\n", "", source, flags=re.M | re.S), flags=re.M)


@unittest.skipUnless(NODE, "node is not installed")
class SportsPageTests(unittest.TestCase):
    def run_js(self, body):
        # POSTs answer from the body: a guide switch is refused (409) while globalThis.full is set, else saved; pins are kept.
        script = """
globalThis.document = { addEventListener() {} };
globalThis.location = { href: "", pathname: "/", hash: "#/sports" };
const ROUTES = %s, REFUSED = %s;
const asked = [], pins = new Set(["Unamerican Football"]);
const answer = (status, data) => ({ ok: status < 300, status, statusText: "", text: async () => JSON.stringify(data) });
globalThis.fetch = async (url, opts = {}) => {
  const m = opts.method || "GET", body = opts.body ? JSON.parse(opts.body) : null;
  asked.push(`${m} ${url}${body ? " " + JSON.stringify(body) : ""}`);
  if (url === "/api/sports/guide") {
    if (globalThis.full) return answer(409, { error: REFUSED, window: { start: 0, stop: 0 }, count: 63 });
    const d = ROUTES["GET /api/sports/day?date=2026-12-06&sport=Unamerican%%20Football"];
    d.leagues[0].in_guide = body.on;
    d.counter.used = body.on ? 13 : 12;
    return answer(200, { guide: [], counter: { used: 13, limit: 100 } });
  }
  if (url === "/api/sports/pin") { body.pinned ? pins.add(body.sport) : pins.delete(body.sport); return answer(200, { pinned: [...pins] }); }
  const hit = ROUTES[`${m} ${url}`];
  return answer(hit ? 200 : 404, hit || { error: "Not found" });
};
%s
%s
%s
Date.now = () => %d;
(async () => { %s })().then((v) => { console.log(JSON.stringify(v)); process.exit(0); }, (e) => { console.error(e); process.exit(1); });
""" % (json.dumps(ROUTES), json.dumps(REFUSED), plain(read("ui.js")), plain(read("api.js")), plain(read("pages", "sports.js")), NOW * 1000, body)
        out = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30, env={**os.environ, "TZ": "America/New_York"})
        if out.returncode:
            raise AssertionError(out.stderr)
        return json.loads(out.stdout)

    def test_opens_on_today_with_the_servers_sport(self):
        got = self.run_js("await pickDay(undefined); return { asked, html: bodyHtml() };")
        self.assertEqual(got["asked"], ["GET /api/sports/day"])     # the server picks today and the first pinned sport
        html = got["html"]
        self.assertIn('aria-selected="true">Schedule<', html)
        self.assertIn("<b class=\"num\">12</b> of <span class=\"num\">100</span> game channels today", html)
        self.assertRegex(html, r'data-date="2026-12-06" aria-pressed="true" title="0 games"><b>Today</b><span class="small">Dec 6</span>')
        self.assertIn('<b>Wed</b><span class="small">Dec 9</span>', html)   # weekday and date, in the local day
        self.assertLess(html.index("Pinned sports"), html.index("All sports"))
        self.assertLess(html.index("Unamerican Football"), html.index("American Football"))
        self.assertIn('aria-current="true"><span class="sp-name">Unamerican Football', html)
        self.assertIn('aria-label="Unpin Unamerican Football"', html)
        self.assertIn('aria-label="Pin Cricket"', html)
        self.assertNotIn("star", html)

    def test_pinned_schedule(self):
        got = self.run_js("""
await pickDay();
const url = "GET /api/sports/day?date=2026-12-06&sport=pinned";
ROUTES[url] = { ...st.day, sport: "pinned" };
await pickSport("pinned");
const html = bodyHtml();
ROUTES[url.replace("06&", "09&")] = { ...st.day, date: "2026-12-09" };
await pickDay("2026-12-09");
await pin("Cricket", true);
await showView("browse");
return { html, asked };""")
        self.assertIn('data-sport="pinned" aria-current="true">Pinned sports</button>', got["html"])
        self.assertEqual(got["asked"].count("GET /api/sports/day?date=2026-12-09&sport=pinned"), 2)
        self.assertEqual(got["asked"][-1], "GET /api/sports/browse?sport=Unamerican%20Football")

    def test_late_pinned_day_cannot_undo_a_pin_saved_in_browse(self):
        got = self.run_js("""
await pickDay();
const url = "GET /api/sports/day?date=2026-12-06&sport=pinned";
ROUTES[url] = { ...ROUTES["GET /api/sports/day"], sport: "pinned" };
const real = globalThis.fetch;
let release;
globalThis.fetch = (path, opts) => {
  const reply = real(path, opts);
  if ("GET " + path !== url || release) return reply;
  return new Promise(resolve => { release = () => resolve(reply); });
};
const pending = pickSport("pinned");
await showView("browse");
await pin("Cricket", true);
ROUTES[url] = { ...ROUTES[url], sports: st.day.sports };
release(); await pending;
return st.day.sports.filter(s => s.pinned).map(s => s.sport);
""")
        self.assertEqual(got, ["Unamerican Football", "Cricket"])

    def test_game_rows(self):
        html = self.run_js("await pickDay(undefined); return bodyHtml();")
        self.assertIn('<span class="sp-when num">17:00</span>', html)   # local start time
        self.assertIn('<span class="sp-live">LIVE</span>', html)    # started, not ended
        self.assertIn('data-team="t:sun">Sunderland</button> v <button type="button" class="sp-link" data-team="t:lee">Leeds', html)   # home v away
        self.assertNotIn("sp-comp", html)                           # the league header names the competition
        self.assertIn('<span class="sp-note bad small">In guide when a source is found</span>', html)
        self.assertIn('<span class="sp-note bad small">Over the 100 a day limit</span>', html)
        self.assertRegex(html, r'class="badge badge-bad">No source<')
        full = self.run_js("return gameHtml(%s);" % json.dumps({**GAME_LIVE, "guide": dict(GAME_LIVE["guide"], pool_full=True)}))
        self.assertIn("All game channel numbers are in use", full)
        self.assertNotIn("a day limit", full)
        quiet = self.run_js("return gameHtml(%s);" % json.dumps({**GAME_NONE, "guide": None}))
        self.assertRegex(quiet, r'class="badge">No source<')   # red only for a game in the guide
        row = self.run_js("return gameHtml(%s);" % json.dumps({**GAME_FC, "on": ["ESPN", "B", "C", "D"]}))
        self.assertIn('<span class="sp-on faint small">ESPN, B, C +1</span>', row)   # the networks, then who has it
        # a badge per provider, each in its own kind's colour
        self.assertRegex(row, r'class="badge badge-ok">FC · Peacock 1</span><span class="badge badge-info">My IPTV · EPL 03[^<]*</span>')
        self.assertIn("Add to guide", html)
        self.assertNotIn("http", html)
        fc = self.run_js("return gameHtml(%s, true);" % json.dumps(GAME_FC))
        self.assertIn("Channel 6003 from Sun 16:00", fc)
        self.assertIn("Mon 16:00", fc)                              # a team's games carry their day
        self.assertIn("Premier League", fc)                         # and their competition
        self.assertRegex(fc, r'class="badge badge-ok">FC · Peacock 1</span><span class="badge badge-info">My IPTV · EPL 03[^<]*</span>')
        self.assertRegex(fc, r"<ol class=\"sp-pop\"><li><b>FC</b> Peacock 1 .*broadcaster Peacock.*<li><b>My IPTV</b> EPL 03")
        # a FastChannels source names its service; the same channel listed twice is one badge
        peacock = {"provider": "FastChannels", "provider_id": "p4", "provider_kind": "fastchannels",
                   "group": "Peacock", "name": "Premier League TV"}
        named = self.run_js("return gameHtml(%s);" % json.dumps({**GAME_FC, "sources": [peacock, peacock]}))
        self.assertEqual(named.count('>Peacock · Premier League TV</span>'), 1)
        self.assertIn('aria-label="Sources: Peacock · Premier League TV"', named)
        bare = self.run_js("return gameHtml(%s);" % json.dumps(GAME_NONE))
        self.assertIn('aria-label="No source (in guide)"', bare)

    def test_rows_open_the_panel_and_a_live_row_plays(self):
        html = self.run_js("return gamesHtml(%s, true);" % json.dumps([GAME_LIVE, GAME_FC, GAME_NONE]))
        self.assertIn('<li class="sp-game" data-game="g3" tabindex="0"', html)
        self.assertIn('data-game="g2" tabindex="0" aria-label="Sunderland v Leeds"', html)
        self.assertEqual(html.count('class="sp-play"'), 1)            # LIVE only, straight to Watch in a new tab
        self.assertIn('<span class="sp-live">LIVE</span><a class="sp-play" href="%s" target="_blank" rel="noopener" aria-label="Watch"' % WATCH, html)
        found = self.run_js("await pickDay(undefined); return [findGame('g3')?.key, findGame('nope')];")
        self.assertEqual(found, ["g3", None])

    def test_panel_of_a_live_game(self):
        html = self.run_js("return panelHtml(%s);" % json.dumps(GAME_LIVE_TEAMS))
        self.assertLess(html.index("<b>Sunderland</b>"), html.index("<b>Leeds</b>"))   # home first, with crests
        self.assertEqual(html.count('class="logo logo-lg"'), 2)
        self.assertIn("EFL Championship", html)
        self.assertIn("since 14:30", html)                             # the local start
        self.assertIn('<a class="btn btn-primary" href="%s" target="_blank" rel="noopener">' % WATCH, html)
        self.assertNotIn("Record", html)
        # each source's provider name (the panel names providers, as the row badges do)
        self.assertRegex(html, r"FC</span><span>Peacock 1<span class=\"faint small\"> · broadcaster Peacock.*My IPTV</span><span>EPL 03")
        # the panel's network line lists every network, uncapped (the row caps at three)
        net = self.run_js("return panelHtml(%s);" % json.dumps({**GAME_LIVE_TEAMS, "on": ["ESPN", "FOX", "CBS", "NBC", "USA"]}))
        self.assertIn("On ESPN, FOX, CBS, NBC, USA", net)
        self.assertRegex(html, r'checked data-guide="league" data-key="l:efl"')
        self.assertRegex(html, r'checked data-guide="team" data-key="t:sun"')
        self.assertRegex(html, r'<input type="checkbox"\s+data-guide="team" data-key="t:lee"')
        held = self.run_js("return panelHtml(%s);" % json.dumps({**GAME_LIVE_TEAMS, "record": {"state": "scheduled", "error": ""}}))
        self.assertIn('data-record="g4" data-on="0">Cancel recording', held)     # a request can be cancelled after kickoff
        self.assertNotIn('data-on="1"', held)
        nosrc = self.run_js("return panelHtml(%s);" % json.dumps({**GAME_LIVE_TEAMS, "sources": [], "badge": None, "watch": None}))
        self.assertNotIn("Watch", nosrc)
        self.assertIn("None of your sources carries this game.", nosrc)

    def test_panel_of_a_game_not_started_and_of_one_ended(self):
        soon = self.run_js("return panelHtml(%s);" % json.dumps(GAME_FC))
        self.assertIn("Starts Monday, Dec 7, 16:00", soon)
        self.assertIn("Channel 6003 from Sun 16:00", soon)              # its guide note
        self.assertNotIn("Watch", soon)
        self.assertIn('data-record="g1" data-on="1">', soon)             # not started: Record
        self.assertIn("<b>Arsenal v. Bournemouth</b>", soon)            # no teams: the title
        ended = self.run_js("return panelHtml(%s);" % json.dumps({**GAME_LIVE, "start": NOW - 20000, "stop": NOW - 10000}))
        self.assertIn("<span>Ended</span><span class=\"faint small\">started Sunday, Dec 6, 09:26</span>", ended)
        self.assertNotIn("Watch", ended)
        self.assertNotIn("Record", ended)

    def test_whole_card_stays_live_to_its_estimate_unless_stopped_or_final(self):
        card = dict(GAME_LIVE, title="Devin Haney vs Liam Paro", league={"name": "Boxing"},
                    start=NOW - 5 * 3600, stop=None, estimated_end=NOW + 2 * 3600)
        row, panel, main, ended, final, stopped = self.run_js("""
const card = %s, now = Date.now() / 1000;
const main = {...card, title: "UFC 334: Main Card", start: now - 3.5 * 3600, estimated_end: now + 1800};
return [gameHtml(card), panelHtml(card), panelHtml(main), panelHtml({...card, estimated_end: now}),
        panelHtml({...card, final: true}), panelHtml({...card, stop: now})];""" % json.dumps(card))
        for html in (row, panel, main):
            self.assertIn("LIVE", html)
            self.assertIn(WATCH, html)
        for html in (ended, final, stopped):
            self.assertIn("<span>Ended</span>", html)
            self.assertNotIn(WATCH, html)

    def test_event_panel_shows_the_schedule_description_as_text(self):
        game = dict(WWE_RAW, desc="World Title Match <live> · Ant vs. Bee\nAt Otter Hall.",
                    image="https://img/card.jpg?a=1&b=2")
        html = self.run_js("return panelHtml(%s);" % json.dumps(game))
        self.assertIn('src="https://img/card.jpg?a=1&amp;b=2"', html)
        self.assertIn('referrerpolicy="no-referrer"', html)
        unsafe = self.run_js("return panelHtml(%s);" % json.dumps(dict(game, image="javascript:bad")))
        self.assertNotIn("sp-art", unsafe)
        self.assertIn("<b>World Title Match &lt;live&gt;</b><br>Ant vs. Bee", html)
        self.assertIn("<p>At Otter Hall.</p>", html)
        self.assertNotIn("<live>", html)

    def test_an_untimed_game_can_be_recorded_all_its_date(self):
        untimed = {**GAME_NONE, "timed": False, "start": NOW - 8 * 3600, "stop": None}    # 12:00 UTC of its date
        html = self.run_js("return panelHtml(%s);" % json.dumps(untimed))
        self.assertIn("time not announced", html)
        self.assertIn('data-record="g2" data-on="1">', html)
        self.assertNotIn("Ended", html)
        final = self.run_js("return panelHtml(%s);" % json.dumps({**untimed, "final": True}))
        self.assertIn("<span>Ended</span>", final)

    def test_record_shows_the_answer_when_the_refresh_fails(self):
        got = self.run_js("""await pickDay(undefined);
const real = globalThis.fetch;
globalThis.fetch = async (url, opts = {}) => url === "/api/sports/record"
  ? answer(200, { record: JSON.parse(opts.body).on ? { state: "held", error: "" } : null, counter: { used: 13, limit: 100 } })
  : url.startsWith("/api/sports/day") ? answer(500, { error: "busy" }) : real(url, opts);
await setRecord("g2", true); const on = findGame("g2").record;
await setRecord("g2", false); return [on, findGame("g2").record];""")
        self.assertEqual(got, [{"state": "held", "error": ""}, None])

    def test_the_last_day_picked_wins_when_answers_come_out_of_order(self):
        got = self.run_js("""await pickDay(undefined);
const real = globalThis.fetch; let release;
globalThis.fetch = async (url, opts) => { if (url.includes("2026-12-09")) await new Promise((r) => { release = r; }); return real(url, opts); };
const wed = pickDay("2026-12-09"), today = pickDay("2026-12-06");
await today; release(); await wed; return st.day.date;""")
        self.assertEqual(got, "2026-12-06")

    def test_games_live_first_then_by_start(self):
        ended = {**GAME_NONE, "key": "g0", "start": NOW - 20000, "stop": NOW - 10000}
        html = self.run_js("return gamesHtml(%s, true);" % json.dumps([GAME_FC, GAME_NONE, ended, GAME_LIVE]))
        at = [html.index(x) for x in ("LIVE", "Sun 09:26", "Sun 17:00", "Mon 16:00")]   # a team's games
        self.assertEqual(at, sorted(at))
        day = self.run_js("await pickDay(undefined); return bodyHtml();")          # a league's games on the day
        self.assertLess(day.index("sp-live"), day.index(">17:00<"))

    def test_switch_on_then_off(self):
        got = self.run_js("""await pickDay(undefined);
await setGuide("league", "l:efl", true); const on = bodyHtml();
await setGuide("league", "l:efl", false); return { on, off: bodyHtml(), asked };""")
        self.assertIn('POST /api/sports/guide {"kind":"league","key":"l:efl","on":true}', got["asked"])
        self.assertIn('POST /api/sports/guide {"kind":"league","key":"l:efl","on":false}', got["asked"])
        self.assertRegex(got["on"], r'checked data-guide="league" data-key="l:efl"><span class="track"></span><span>In guide<')
        self.assertIn("<b class=\"num\">13</b> of", got["on"])
        self.assertRegex(got["off"], r'<input type="checkbox"\s+data-guide="league" data-key="l:efl"><span class="track"></span><span>Add to guide<')
        self.assertNotIn("sp-err", got["off"])

    def test_refused_switch_pops_the_servers_message_by_the_clicked_switch_until_the_next_click(self):
        # a small DOM: elements added to the page, the document's listeners, and the clicked switch
        got = self.run_js("""const added = [], on = {};
const el = () => ({ attrs: {}, style: { setProperty() {} }, classList: { add() {}, remove() {}, toggle() {} },
  setAttribute(k, v) { this.attrs[k] = v; }, getBoundingClientRect: () => ({ left: 0, top: 0, width: 300, height: 80 }),
  remove() { added.splice(added.indexOf(this), 1); } });
Object.assign(globalThis, { innerWidth: 390, innerHeight: 844, scrollX: 0, scrollY: 0 });
globalThis.document = { createElement: el, body: { appendChild: (x) => added.push(x) },
  addEventListener: (k, f) => { on[k] = f; }, removeEventListener: (k, f) => { if (on[k] === f) delete on[k]; } };
const sw = { isConnected: true, getBoundingClientRect: () => ({ left: 40, top: 100, right: 160, bottom: 124, width: 120, height: 24 }) };
const input = { checked: true, closest: () => sw };
await pickDay(undefined); const onLoad = added.length;
globalThis.full = true; await setGuide("league", "l:efl", true, input);
const shown = added.map((x) => ({ html: x.innerHTML, role: x.attrs.role, cls: x.className, top: x.style.top }));
const html = bodyHtml(), checked = input.checked;
on.click(); const afterClick = added.length;
await setGuide("league", "l:efl", true, input); on.keydown({ key: "Escape" }); const afterEsc = added.length;
await setGuide("league", "l:efl", true, input); await pickDay("2026-12-09"); const afterDraw = added.length;
await setGuide("league", "l:efl", true); const noAnchor = added.length;
return { onLoad, shown, html, checked, afterClick, afterEsc, afterDraw, noAnchor, listeners: Object.keys(on) };""")
        self.assertEqual(got["onLoad"], 0)                          # never on load
        self.assertEqual(len(got["shown"]), 1)
        shown = got["shown"][0]
        self.assertIn("Saturday 00:00 to Sunday 00:00 would have 63 game channels", shown["html"])
        self.assertEqual(shown["role"], "alert")
        self.assertIn("popover", shown["cls"])
        self.assertEqual(shown["top"], "134px")                     # under the switch
        self.assertFalse(got["checked"])                            # the switch flips back
        self.assertNotIn("63 game channels", got["html"])           # never beside the switch's copies
        self.assertNotIn("sp-err", got["html"])
        self.assertEqual(got["afterClick"], 0)                      # the next click closes it
        self.assertEqual(got["afterEsc"], 0)
        self.assertEqual(got["afterDraw"], 0)                       # so does a redraw
        self.assertEqual(got["noAnchor"], 0)
        self.assertEqual(got["listeners"], [])

    # The panel lives in a modal outside the page: a fake openModal keeps its change listener and body, and a fake
    # server marks the day's games after a guide POST, as the real one does.
    PANEL = """const added = [], on = {};
const el = () => ({ attrs: {}, style: { setProperty() {} }, classList: { add() {}, remove() {}, toggle() {} },
  setAttribute(k, v) { this.attrs[k] = v; }, getBoundingClientRect: () => ({ left: 0, top: 0, width: 300, height: 80 }),
  remove() { added.splice(added.indexOf(this), 1); } });
Object.assign(globalThis, { innerWidth: 390, innerHeight: 844, scrollX: 0, scrollY: 0 });
globalThis.document = { createElement: el, body: { appendChild: (x) => added.push(x) },
  addEventListener: (k, f) => { on[k] = f; }, removeEventListener: (k, f) => { if (on[k] === f) delete on[k]; } };
let modal = null;
openModal = ({ title, body, onClose }) => { const h = {};
  modal = { title, closed: false, el: { classList: { add() {} }, addEventListener: (k, f) => { h[k] = f; } }, body: { innerHTML: body },
            change: (t) => h.change({ target: { closest: () => t } }), click: (t) => h.click({ target: { closest: () => t } }),
            close() { this.closed = true; onClose(); } };
  return modal; };
const real = globalThis.fetch;
globalThis.fetch = async (url, opts = {}) => {
  const r = await real(url, opts);
  if (url === "/api/sports/record" && !globalThis.full) {
    const b = JSON.parse(opts.body);
    for (const d of [ROUTES["GET /api/sports/day"], ROUTES["GET /api/sports/day?date=2026-12-06&sport=Unamerican%20Football"]])
      for (const g of d.leagues.flatMap((l) => l.games)) if (g.key === b.key) g.record = b.on ? { state: "held", error: "" } : null;
    return answer(200, { record: b.on ? { state: "held", error: "" } : null, counter: { used: 13, limit: 100 } });
  }
  if (url === "/api/sports/record") return answer(409, { error: REFUSED, window: { start: 0, stop: 0 }, count: 63 });
  if (url === "/api/sports/guide" && r.ok) {
    const b = JSON.parse(opts.body);
    for (const d of [ROUTES["GET /api/sports/day"], ROUTES["GET /api/sports/day?date=2026-12-06&sport=Unamerican%20Football"]])
      for (const g of d.leagues.flatMap((l) => l.games)) {
        if (b.kind === "league" && g.league.key === b.key) g.league = { ...g.league, in_guide: b.on };
        if (b.kind === "team") g.teams = g.teams.map((t) => t.key === b.key ? { ...t, in_guide: b.on } : t);
      } }
  return r; };
// a switch in the panel: the input the change event comes from, inside its label
const sw = { isConnected: true, getBoundingClientRect: () => ({ left: 40, top: 300, right: 160, bottom: 324, width: 120, height: 24 }) };
const flip = (kind, key, checked) => ({ dataset: { guide: kind, key }, checked, closest: () => sw });
await pickDay(undefined); openGame("g2");
"""

    def test_panel_switches_save_and_draw_the_panel_again(self):
        got = self.run_js(self.PANEL + """const before = modal.body.innerHTML, n = asked.length;
await modal.change(flip("league", "l:efl", true)); const league = modal.body.innerHTML;
await modal.change(flip("team", "t:lee", true)); const team = modal.body.innerHTML;
await modal.change(flip("team", "t:lee", false));
return { title: modal.title, before, league, team, off: modal.body.innerHTML, posts: asked.slice(n).filter((a) => a.startsWith("POST")),
         gets: asked.slice(n).filter((a) => a.startsWith("GET")).length, popups: added.length };""")
        self.assertEqual(got["title"], "Sunderland v Leeds")
        self.assertRegex(got["before"], r'<input type="checkbox"\s+data-guide="league" data-key="l:efl"')
        self.assertEqual(got["posts"], ['POST /api/sports/guide {"kind":"league","key":"l:efl","on":true}',
                                        'POST /api/sports/guide {"kind":"team","key":"t:lee","on":true}',
                                        'POST /api/sports/guide {"kind":"team","key":"t:lee","on":false}'])
        self.assertGreaterEqual(got["gets"], 3)                    # each switch fetches the day again
        self.assertRegex(got["league"], r'checked data-guide="league" data-key="l:efl"><span class="track"></span><span>In guide<')
        self.assertRegex(got["league"], r'<input type="checkbox"\s+data-guide="team" data-key="t:lee"')
        self.assertRegex(got["team"], r'checked data-guide="league" data-key="l:efl"')
        self.assertRegex(got["team"], r'checked data-guide="team" data-key="t:lee"><span class="track"></span><span>In guide<')
        self.assertRegex(got["team"], r'<input type="checkbox"\s+data-guide="team" data-key="t:sun"')   # the other side alone
        self.assertRegex(got["off"], r'<input type="checkbox"\s+data-guide="team" data-key="t:lee"><span class="track"></span><span>Add to guide<')
        self.assertEqual(got["popups"], 0)

    def test_refused_switch_in_the_panel_flips_back_and_pops_by_it(self):
        got = self.run_js(self.PANEL + """const before = modal.body.innerHTML; globalThis.full = true;
const input = flip("league", "l:efl", true); await modal.change(input);
const shown = added.map((x) => ({ html: x.innerHTML, role: x.attrs.role, top: x.style.top }));
const after = modal.body.innerHTML, checked = input.checked, open = !modal.closed;
on.click(); return { shown, same: after === before, checked, open, left: added.length, asked };""")
        self.assertIn('POST /api/sports/guide {"kind":"league","key":"l:efl","on":true}', got["asked"])
        self.assertEqual(len(got["shown"]), 1)
        self.assertIn("would have 63 game channels", got["shown"][0]["html"])
        self.assertEqual(got["shown"][0]["role"], "alert")
        self.assertEqual(got["shown"][0]["top"], "334px")          # under the panel's switch
        self.assertFalse(got["checked"])                           # flipped back
        self.assertTrue(got["same"])                               # the panel is not drawn again
        self.assertTrue(got["open"])                               # and stays open
        self.assertEqual(got["left"], 0)                           # the next click closes the message

    def test_search_refresh_keeps_the_result_or_returns_to_search(self):
        got = self.run_js("""
globalThis.CSS = { escape: String };
const focused = [];
const target = name => ({ focus: () => focused.push(name) });
root = { querySelector: q => q === "#spQ" && target("search") };
for (const attrs of [{ team: "club" }, { fav: "team", key: "club" }, { guide: "league", key: "cup" }]) {
  const attributes = Object.entries(attrs).map(([key, value]) => ({ name: "data-" + key, value }));
  const selector = attributes.map(x => `[${x.name}="${x.value}"]`).join("");
  for (const state of ["present", "removed", "empty"]) {
    document.activeElement = { attributes, closest: q => q === ".sp-results" ? {} : null };
    const results = { querySelector: q => q === selector && state === "present" && target("results") };
    keepFocus({ contains: () => true, querySelector: q =>
      q === ".sp-results" ? (state === "empty" ? null : results) : q === selector && target("schedule")
    }, () => {});
  }
}
return focused;""")
        self.assertEqual(got, ["results", "search", "search"] * 3)

    RECORD_PANEL = PANEL + """
globalThis.CSS = { escape: String };
let button;
const other = {};
const body = modal.body;
Object.defineProperty(body, "innerHTML", { set(html) {
  if (button) button.isConnected = false;
  const action = html.match(/data-record="g2" data-on="([01])"/)[1];
  button = { ...sw, innerHTML: action === "1" ? "Record" : "Cancel recording", dataset: { record: "g2", on: action },
    attributes: [{ name: "data-record", value: "g2" }, { name: "data-on", value: action }],
    focus() { document.activeElement = this; },
    set disabled(value) { if (value) document.activeElement = null; } };
}});
body.contains = a => a === button;
body.querySelector = q => ['[data-record="g2"]', '[data-record]'].includes(q) ? button : null;
body.innerHTML = panelHtml(findGame("g2"));
"""

    def test_missing_controls_and_reopened_panel_report_refusals_once(self):
        got = self.run_js(self.PANEL + """
const messages = [];
toast = (title, message) => messages.push(message);
globalThis.full = true;
const guide = () => modal.change(flip("league", "l:efl", true));
const pending = guide();
sw.isConnected = false;
modal.body.querySelector = () => null;
const record = modal.click({ dataset: { on: "1" } });
findGame("g2").start = Date.now() / 1000;
modal.redraw();
await Promise.all([pending, record]);
const late = guide();
openGame("g2");
await late;
return messages;""")
        self.assertEqual(got, [REFUSED] * 3)

    def test_panel_changes_send_refusals_to_toasts_until_leaving_sports(self):
        got = self.run_js(self.PANEL + """
const messages = [];
toast = (title, message, kind) => messages.push([message, kind]);
globalThis.full = true;
modal.close();
const input = flip("league", "l:efl", true);
const page = setGuide("league", "l:efl", true, input);
openGame("g2");
await page;
const record = modal.click({ ...sw, dataset: { on: "1" } });
modal.close();
await record;
openGame("g2");
globalThis.fetch = async () => answer(503, { error: "DVR unavailable" });
const cancel = modal.click({ ...sw, dataset: { on: "0" } });
openGame("g3");
await cancel;
const late = [modal.change(flip("league", "l:efl", true)), modal.click({ ...sw, dataset: { on: "0" } })];
unmount();
await Promise.all(late);
return [input.checked, added.length, messages];""")
        self.assertEqual(got, [False, 0, [[REFUSED, "bad"], [REFUSED, "bad"], ["DVR unavailable", "bad"]]])

    def test_record_refusal_follows_redraw_but_never_a_reopened_panel(self):
        got = self.run_js(self.RECORD_PANEL + """
globalThis.full = true;
const messages = [];
toast = (title, message) => messages.push(message);
button.focus();
const pending = modal.click(button), before = button.innerHTML;
findGame("g2").league.in_guide = !findGame("g2").league.in_guide;
modal.redraw();
const during = button.innerHTML;
await modal.click(button);
await pending;
const checks = [before, during, button.innerHTML, document.activeElement === button,
  !button.ariaDisabled, added.length, asked.filter(a => a.startsWith("POST")).length];
hideRefused();
const late = modal.click(button);
openGame("g2");
await late;
return [...checks, added.length, messages];""")
        self.assertEqual(got, ["Saving...", "Saving...", "Record", True, True, 1, 1, 0, [REFUSED]])

    def test_record_focus_survives_refusal_and_action_changes_without_stealing_focus(self):
        got = self.run_js(self.RECORD_PANEL + """
const checks = [];
for (const step of ["refused", "record", "cancel", "move"]) {
  globalThis.full = step === "refused";
  button.focus();
  const pending = modal.click(button);
  checks.push(document.activeElement === button && button.ariaDisabled === "true");
  await modal.click(button);
  if (step === "move") document.activeElement = other;
  await pending;
  checks.push(document.activeElement === (step === "move" ? other : button) && !button.ariaDisabled, button.dataset.on);
}
return [checks, asked.filter(a => a.startsWith("POST")).length];""")
        self.assertEqual(got, [[True, True, "1", True, True, "0", True, True, "1", True, True, "0"], 4])

    def test_record_then_cancel_in_the_panel(self):
        got = self.run_js(self.PANEL + """const before = modal.body.innerHTML, n = asked.length;
const btn = (on) => ({ dataset: { record: "g2", on: on ? "1" : "0" }, ...sw });
await modal.click(btn(true)); const held = modal.body.innerHTML, row = bodyHtml();
await modal.click(btn(false));
return { before, held, row, off: modal.body.innerHTML, posts: asked.slice(n).filter((a) => a.startsWith("POST")) };""")
        self.assertIn('<button type="button" class="btn btn-primary" data-record="g2" data-on="1">', got["before"])
        self.assertEqual(got["posts"], ['POST /api/sports/record {"key":"g2","on":true}',
                                        'POST /api/sports/record {"key":"g2","on":false}'])
        self.assertIn("Record requested: scheduled in Channels DVR once its channel is in the guide", got["held"])
        self.assertIn('data-record="g2" data-on="0">Cancel recording</button>', got["held"])
        self.assertIn('<span class="sp-teams"><span class="sp-rec" role="img" aria-label="Record requested"', got["row"])
        self.assertIn('data-record="g2" data-on="1">', got["off"])

    def test_refused_record_pops_the_servers_message_by_the_button(self):
        got = self.run_js(self.PANEL + """globalThis.full = true; const before = modal.body.innerHTML;
const b = { dataset: { record: "g2", on: "1" }, disabled: false, ...sw };
await modal.click(b);
return { shown: added.map((x) => x.innerHTML), same: modal.body.innerHTML === before, disabled: b.disabled };""")
        self.assertEqual(len(got["shown"]), 1)
        self.assertIn("would have 63 game channels", got["shown"][0])
        self.assertTrue(got["same"])
        self.assertFalse(got["disabled"])

    def test_record_states(self):
        got = self.run_js("""const g = (record) => ({ key: "g9", record });
return [recordHtml(g({ state: "scheduled", error: "" })), recordHtml(g({ state: "failed", error: "Channels DVR answered 500" })),
        gameHtml({ ...%s, record: { state: "scheduled", error: "" } }), gameHtml({ ...%s, record: { state: "failed", error: "x" } }),
        gameHtml(%s)];""" % (json.dumps(GAME_FC), json.dumps(GAME_FC), json.dumps(GAME_FC)))
        self.assertIn('<span class="sp-note small ok"><span class="sp-rec on"', got[0])
        self.assertIn("Recording scheduled in Channels DVR", got[0])
        self.assertIn('<span class="sp-note bad small">Could not schedule the recording: Channels DVR answered 500</span>', got[1])
        self.assertIn("Cancel recording", got[1])
        self.assertIn('class="sp-rec on" role="img" aria-label="Recording scheduled"', got[2])
        self.assertIn('class="sp-rec bad" role="img" aria-label="Could not schedule the recording"', got[3])
        self.assertNotIn("sp-rec", got[4])

    # A motorsport league in the guide shows its four session boxes: Schedule, Browse and the game panel.
    F1 = """const game = { key: "f1", start: %d, stop: null, title: "Miami Grand Prix Qualifying", session: "qualifying", teams: [], badge: null, sources: [],
  guide: null, league: { key: "l:f1", name: "Formula 1", in_guide: true, sessions: ["qualifying", "race"] } };
const league = (more) => ({ key: "l:f1", name: "Formula 1", country: "", kind: "league", logo: "", games: [game], teams: [], ...more });
const boxes = (html) => [...html.matchAll(/data-session="(\\w+)" data-key="l:f1"( checked)?>/g)].map((m) => m[1] + (m[2] ? "+" : ""));
""" % (NOW + 7200)

    def test_session_boxes_only_under_a_motorsport_league_in_the_guide(self):
        got = self.run_js(self.F1 + """const on = league({ in_guide: true, sessions: ["qualifying", "race"] });
const day = (l) => scheduleHtml({ date: "2026-12-06", sport: "Motorsport", days: [], leagues: [l] });
const tree = (l) => browseHtml({ sport: "Motorsport", countries: [{ country: "International", leagues: [l] }] });
return { html: sessionsHtml("l:f1", ["race"]), day: boxes(day(on)), tree: boxes(tree(on)), panel: boxes(panelHtml(game)),
  all: boxes(day(league({ in_guide: true, sessions: ["practice", "sprint", "qualifying", "race"] }))),
  off: [day(league({ in_guide: false, sessions: null })), tree(league({ in_guide: false, sessions: null })),
        day(league({ in_guide: true })), tree(league({ in_guide: true })), sessionsHtml("l:f1", null), sessionsHtml("l:f1"),
        panelHtml({ ...game, league: { key: "l:f1", name: "Formula 1", in_guide: false, sessions: null } })].map((h) => h.includes("sp-session")),
  lhead: /<div class="sp-head">.*?data-guide="league".*?<div class="sp-sessions".*?<\\/div><\\/div><div id="sp-kids-[0-9]+" class="sp-kids" hidden><ul class="sp-games">/s.test(day(on)),
  summary: /<div class="sp-head">(?:(?!class="sp-kids").)*class="sp-sessions"/s.test(tree(on)) };""")
        picked = ["practice", "sprint", "qualifying+", "race+"]
        self.assertEqual((got["day"], got["tree"], got["panel"]), (picked, picked, picked))
        self.assertEqual(got["all"], ["practice+", "sprint+", "qualifying+", "race+"])
        self.assertEqual(got["off"], [False] * 7)       # not in the guide, another sport, no list
        self.assertTrue(got["lhead"])                   # inside the league header's row, over its games
        self.assertTrue(got["summary"])                 # and in the Browse row itself, seen without opening it
        self.assertIn('role="group" aria-label="Sessions in the guide"', got["html"])
        self.assertIn('<label class="sp-session"><span class="check"><input type="checkbox" data-session="practice" '
                      'data-key="l:f1"></span>Practice</label>', got["html"])
        self.assertIn('data-session="race" data-key="l:f1" checked></span>Race</label>', got["html"])

    SESSION_BOX = """const added = [], on = {};
const el = () => ({ attrs: {}, style: { setProperty() {} }, classList: { add() {}, remove() {}, toggle() {} },
  setAttribute(k, v) { this.attrs[k] = v; }, getBoundingClientRect: () => ({ left: 0, top: 0, width: 300, height: 80 }),
  remove() { added.splice(added.indexOf(this), 1); } });
Object.assign(globalThis, { innerWidth: 390, innerHeight: 844, scrollX: 0, scrollY: 0 });
globalThis.document = { createElement: el, body: { appendChild: (x) => added.push(x) },
  addEventListener: (k, f) => { on[k] = f; }, removeEventListener: (k, f) => { if (on[k] === f) delete on[k]; } };
// the four boxes of one league: Practice was just unticked, or Sprint just ticked
const label = { isConnected: true, getBoundingClientRect: () => ({ left: 40, top: 200, right: 120, bottom: 218, width: 80, height: 18 }) };
const group = { boxes: [], querySelectorAll(q) { return q === "input:checked" ? this.boxes.filter((b) => b.checked) : []; } };
const box = (session, checked) => { const b = { dataset: { session, key: "l:f1" }, checked,
  closest: (q) => q === ".sp-sessions" ? group : q.includes(".sp-session") ? label : b }; group.boxes.push(b); return b; };
const [practice, sprint] = [box("practice", false), box("sprint", true)]; box("qualifying", true); box("race", true);
await pickDay(undefined); const n = asked.length;
"""

    def test_a_session_box_saves_the_leagues_picked_sessions(self):
        got = self.run_js(self.SESSION_BOX + """const saved = await onChange({ target: practice });
const other = onChange({ target: { closest: () => null } });
return { saved, other, posts: asked.slice(n).filter((a) => a.startsWith("POST")), gets: asked.slice(n).filter((a) => a.startsWith("GET")).length, popups: added.length };""")
        self.assertEqual(got["posts"], ['POST /api/sports/guide {"kind":"league","key":"l:f1","on":true,'
                                        '"sessions":["sprint","qualifying","race"]}'])
        self.assertTrue(got["saved"])
        self.assertIsNone(got["other"])                 # a change of anything else is not the page's
        self.assertGreaterEqual(got["gets"], 1)         # the day is read again: the counter and each game's note
        self.assertEqual(got["popups"], 0)

    def test_a_refused_session_box_flips_back_and_pops_the_servers_message_by_it(self):
        got = self.run_js(self.SESSION_BOX + """globalThis.full = true;
const saved = await onChange({ target: sprint });
const shown = added.map((x) => ({ html: x.innerHTML, role: x.attrs.role, top: x.style.top }));
on.click(); return { saved, shown, sprint: sprint.checked, practice: practice.checked, left: added.length, posts: asked.slice(n).filter((a) => a.startsWith("POST")) };""")
        self.assertEqual(got["posts"], ['POST /api/sports/guide {"kind":"league","key":"l:f1","on":true,'
                                        '"sessions":["sprint","qualifying","race"]}'])
        self.assertFalse(got["saved"])
        self.assertEqual((got["sprint"], got["practice"]), (False, False))      # only the clicked box flips back
        self.assertEqual(len(got["shown"]), 1)
        self.assertIn("would have 63 game channels", got["shown"][0]["html"])
        self.assertEqual((got["shown"][0]["role"], got["shown"][0]["top"]), ("alert", "228px"))     # under the box
        self.assertEqual(got["left"], 0)

    def test_pin_moves_a_sport(self):
        got = self.run_js("""await pickDay(undefined);
await pin("Cricket", true); const pinned = sportsListHtml(st.day.sports, st.sport);
await pin("Unamerican Football", false); return { pinned, unpinned: sportsListHtml(st.day.sports, st.sport), asked };""")
        self.assertIn('POST /api/sports/pin {"sport":"Cricket","pinned":true}', got["asked"])
        head, rest = got["pinned"].split("All sports")
        self.assertIn('data-pin="Cricket" aria-pressed="true" aria-label="Unpin Cricket"', head)
        self.assertNotIn("Cricket", rest)
        head, rest = got["unpinned"].split("All sports")
        self.assertNotIn("Unamerican Football", head)
        self.assertIn('aria-label="Pin Unamerican Football"', rest)

    def test_day_leagues_start_closed_and_stay_as_left(self):
        got = self.run_js("""await pickDay(undefined); const closed = bodyHtml();
st.open.add("s:l:efl"); await setGuide("league", "l:efl", true); return { closed, opened: bodyHtml() };""")
        self.assertIn('<div class="sp-node sp-league" data-id="s:l:efl" data-row="l:efl"><div class="sp-head">', got["closed"])
        self.assertIn('<button type="button" class="sp-link" data-league="l:efl"><b>EFL Championship</b></button>', got["closed"])
        self.assertIn(">2 games<", got["closed"])                    # the count shows while closed
        self.assertIn('data-id="s:l:efl" data-open data-row="l:efl"', got["opened"])    # kept through the refresh

    def test_day_change(self):
        got = self.run_js("await pickDay(undefined); await pickDay('2026-12-09'); return { asked, html: bodyHtml() };")
        self.assertEqual(got["asked"][-1], "GET /api/sports/day?date=2026-12-09&sport=Unamerican%20Football")
        self.assertRegex(got["html"], r'data-date="2026-12-09" aria-pressed="true"[^>]*><b>Wed</b>')
        self.assertRegex(got["html"], r'data-date="2026-12-06" aria-pressed="false"[^>]*><b>Today</b>')

    def test_search_results_carry_switches_and_only_the_newest_answer_is_drawn(self):
        got = self.run_js("""const real = globalThis.fetch;   // the older search answers last
globalThis.fetch = async (u, o) => { if (u.includes("zzz")) await new Promise((r) => setTimeout(r, 50)); return real(u, o); };
await Promise.all([search("zzz"), search("sunder")]);
const html = bodyHtml();
await setGuide("team", "t:sun", true);
return { html, asked, none: resultsHtml({ leagues: [], teams: [] }) };""")
        html = got["html"]
        self.assertIn('data-league="l:efl">EFL Championship<', html)
        self.assertIn('data-team="t:sun">Sunderland<', html)
        self.assertIn("Unamerican Football · EFL Championship · FA Cup", html)
        self.assertIn('data-guide="team" data-key="t:sun"', html)
        self.assertIn('data-guide="league" data-key="l:efl"', html)
        self.assertIn('POST /api/sports/guide {"kind":"team","key":"t:sun","on":true}', got["asked"])
        self.assertEqual(got["asked"][-1], "GET /api/sports/search?q=sunder")   # the results are fetched again
        self.assertIn("No team or league matches", got["none"])

    def test_the_search_box_filters_the_view_in_place(self):
        got = self.run_js("""Object.assign(ROUTES, { "GET /api/sports/search?q=england": { leagues: [], teams: [], countries: ["England"] },
  "GET /api/sports/search?q=ngland": { leagues: [], teams: [] }, "GET /api/sports/search?q=leeds": { leagues: [], teams: [] } });
await pickDay(undefined); await search("sunder"); const team = bodyHtml();
await search("england"); const country = bodyHtml();
await search("ngland"); const inside = bodyHtml();
await showView("browse"); await search("leeds"); const browse = bodyHtml();
return { team, country, inside, browse };""")
        team = got["team"]
        self.assertIn('data-id="s:l:efl" data-open', team)                # opened to the games that match
        self.assertIn('data-game="g2"', team)                       # Sunderland v Leeds
        self.assertNotIn('data-game="g3"', team)                    # a game of other clubs is left out
        self.assertIn("sp-days", team)                              # the day stays
        self.assertNotIn("sp-results", team)                        # what the view shows is not listed again
        self.assertIn('data-game="g3"', got["country"])             # a country named: all of its leagues
        self.assertIn("No Unamerican Football league or club on this day matches.", got["inside"])   # never inside a word
        self.assertIn("No team or league matches.", got["inside"])
        browse = got["browse"]
        self.assertIn('data-id="c:England" data-open', browse)
        self.assertIn('data-id="l:l:efl" data-open', browse)              # a league opened at its club
        self.assertNotIn("Champions League", browse)

    def test_a_club_or_a_league_alone_from_the_address(self):
        got = self.run_js("""await pickDay(undefined); await search("sunder");
openTeam("t:lee"); const hash = location.hash; await follow(); const team = bodyHtml(); const q = st.q;
location.hash = "#/sports/browse?league=l%3Aefl"; await follow(); const league = bodyHtml();
location.hash = "#/sports"; await follow();
return { hash, team, q, league, back: bodyHtml(), asked, parsed: [parseHash("#/sports/browse"), parseHash("#/sports")] };""")
        self.assertEqual(got["hash"], "#/sports/browse?team=t%3Alee")    # a name sets the address, so Back works
        self.assertEqual(got["q"], "")                              # picking a team leaves the search
        self.assertIn("GET /api/sports/team?key=t%3Alee", got["asked"])
        team = got["team"]
        self.assertIn('aria-selected="true">Browse<', team)
        self.assertIn('data-tab="browse"', team)                    # back to the sport's tree
        self.assertRegex(team, r'checked data-guide="team" data-key="t:lee"><span class="track"></span><span>In guide<')
        self.assertIn("Arsenal v. Bournemouth", team)               # every competition
        self.assertIn("Channel 6003 from Sun 16:00", team)
        league = got["league"]
        self.assertIn("GET /api/sports/league?key=l%3Aefl", got["asked"])
        self.assertIn("<b>EFL Championship</b>", league)
        self.assertIn('data-game="g2"', league)                     # its games
        self.assertIn('data-team="t:lee">Leeds</button>', league)   # and its clubs, each opening alone
        self.assertNotIn("sp-comp", league)                         # the header names the competition
        self.assertIn("sp-days", got["back"])
        self.assertEqual(got["parsed"], [{"view": "browse", "focus": None}, {"view": "schedule", "focus": None}])

    def test_a_late_answer_never_replaces_the_sport_picked_after_it(self):
        got = self.run_js("""await pickDay(undefined);
const b = ROUTES["GET /api/sports/browse?sport=Unamerican%20Football"];
ROUTES["GET /api/sports/browse?sport=Cricket"] = { ...b, sport: "Cricket" };
const real = globalThis.fetch; let release;
globalThis.fetch = (url, o) => url.includes("browse?sport=Unamerican") ? new Promise((r) => { release = () => r(real(url, o)); }) : real(url, o);
const first = loadBrowse("Unamerican Football"), second = loadBrowse("Cricket");
await second; release(); await first;
return st.browse.sport;""")
        self.assertEqual(got, "Cricket")

    def test_focus_failure_stays_off_cached_browse_and_schedule(self):
        got = self.run_js("""
await pickDay(); await showView("browse");
const checks = [];
for (const [kind, view] of [["league", "browse"], ["team", "schedule"]]) {
  await openFocus(kind, "gone");
  const html = bodyHtml(), reads = asked.length;
  checks.push(html.includes("Not found") && html.includes("data-retryfocus") && !html.includes("Loading..."));
  await showView(view);
  checks.push(asked.length === reads && !bodyHtml().includes("Not found"));
}
return checks;""")
        self.assertEqual(got, [True] * 4)

    def test_retry_announcement_changes_only_when_visible_errors_change(self):
        got = self.run_js(r"""
await pickDay();
const changes = [];
let current = "";
const live = { get textContent() { return current; }, set textContent(text) { current = text; changes.push(text); } };
const body = { querySelectorAll(q) {
  if (q !== "[data-retry-message]") return [];
  return Array.from(this.innerHTML.matchAll(/<span data-retry-message>([^<]+)<\/span>/g), m => ({textContent: m[1]}));
} };
root = { querySelector: q => q === "#spBody" ? body : q === "#spErrors" ? live : null };
st.error = {message:"Offline"};
draw(); draw();
const insertedAlert = body.innerHTML.includes('role="alert"');
st.error.pending = true;
draw(); draw();
st.error.pending = false;
draw();
st.error = null;
draw();
return [insertedAlert, changes];""")
        self.assertEqual(got, [False, ["Offline", "", "Offline", ""]])

    def test_focus_retry_refresh_and_late_answers(self):
        got = self.run_js("""
await pickDay();
const pending = [], team = ROUTES["GET /api/sports/team?key=t%3Alee"];
api.sportsTeam = key => new Promise((resolve, reject) => pending.push({ key, resolve, reject }));
const retry = { dataset: { retryfocus: "1" }, closest: q => q === "button" ? retry : null };
const click = () => onClick({ target: retry });
const fail = () => pending.shift().reject(new Error("<lost>"));
const first = openFocus("team", "t:lee");
fail(); await first;
const failed = () => bodyHtml().includes("&lt;lost&gt;");
const checks = [failed()];
const again = click();
await click();
checks.push(failed() && pending.length === 1 && pending[0]?.key === "t:lee" &&
  bodyHtml().includes('data-retryfocus="1" aria-disabled="true">Retrying...'));
fail(); await again;
checks.push(failed());
const last = click();
pending.shift().resolve(team); await last;
checks.push(bodyHtml().includes("Leeds") && !failed());
const old = openFocus("team", "t:lee"), refresh = reload();
pending.pop().resolve(team); await refresh;
fail(); await old;
checks.push(st.focus.data === team && !failed());
const late = openFocus("team", "gone");
await showView("schedule");
fail(); await late;
return [...checks, !failed() && !st.focus];""")
        self.assertEqual(got, [True] * 6)

    def test_saved_guide_switch_keeps_games_but_blocks_repeat_writes_until_retry(self):
        got = self.run_js("""
await pickDay();
const checks = [];
for (const [kind, key] of [["league", "l:efl"], ["team", "t:lee"]]) {
  const route = "GET /api/sports/" + kind + "?key=" + encodeURIComponent(key);
  const data = ROUTES[route];
  await openFocus(kind, key);
  delete ROUTES[route];
  const input = { dataset: { guide: kind, key }, checked: !data.in_guide, closest: () => input };
  const saved = await onChange({ target: input });
  const html = bodyHtml();
  checks.push(saved && html.includes("Could not refresh") && html.includes("Not found") &&
    html.includes('data-game="g2"') && html.includes("data-retryfocus") &&
    panelHtml(findGame("g2")).includes("Retry") && panelHtml(findGame("g2")).includes('aria-disabled="true"'));
  const before = asked.length;
  await onChange({ target: input });
  const button = dataset => ({ dataset, closest: function(q) { return q === "button" ? this : null; } });
  await onClick({ target: button({ fav: kind, key }) });
  checks.push(asked.length === before && input.checked === data.in_guide);
  ROUTES[route] = { ...data, in_guide: !data.in_guide };
  const retry = button({ retryfocus: "1" });
  const reading = onClick({ target: retry });
  await onClick({ target: retry });
  await reading;
  checks.push(asked.length === before + 1 && st.focus.data.in_guide !== data.in_guide &&
    !bodyHtml().includes("data-retryfocus") && !settingsStale());
}
return checks;""")
        self.assertEqual(got, [True] * 6)

    def test_focus_refresh_accepts_session_changes_and_ignores_a_late_reply(self):
        got = self.run_js(self.SESSION_BOX + """
const league = { league: { key: "l:f1", name: "Formula 1" }, in_guide: true, sessions: ["race"] };
api.sportsLeague = async () => league;
await openFocus("league", "l:f1");
let release;
api.sportsLeague = () => new Promise(resolve => { release = resolve; });
const older = reload();
api.sportsLeague = async () => ({ ...league, sessions: ["sprint", "qualifying", "race"] });
const saved = await onChange({ target: sprint });
const guide = { dataset: { guide: "league", key: "l:f1" }, checked: false, closest: () => guide };
const changed = await onChange({ target: guide });
release(league); await older;
return [saved && changed, st.focus.data.sessions, asked.filter(a => a.startsWith("POST")).length];""")
        self.assertEqual(got, [True, ["sprint", "qualifying", "race"], 2])

    def test_game_opened_during_focus_refresh_gets_fresh_usable_switches(self):
        got = self.run_js(self.PANEL + """
await openFocus("league", "l:efl");
const league = st.focus.data;
let release;
api.sportsLeague = () => new Promise(resolve => { release = resolve; });
const pending = reload();
openGame("g2");
const enabled = () => !modal.body.innerHTML.includes("disabled");
const before = enabled();
const updated = JSON.parse(JSON.stringify(league));
updated.games[0].league.in_guide = true;
release(updated); await pending;
api.sportsLeague = async () => updated;
const fresh = modal.body.innerHTML.includes('checked data-guide="league"');
return [before, enabled(), fresh, await modal.change(flip("team", "t:lee", true))];""")
        self.assertEqual(got, [True] * 4)

    def test_refresh_after_failed_pick_keeps_switches_usable(self):
        got = self.run_js("""
await pickDay();
await pickSport("Cricket");
const pending = reload();
const usable = !settingsStale() && !bodyHtml().includes("disabled aria-disabled");
await pending;
return usable;""")
        self.assertTrue(got)

    def test_failed_repick_supersedes_pending_settings_refresh(self):
        got = self.run_js("""
const checks = [];
for (const method of ["sportsDay", "sportsBrowse"]) {
  reset(); await pickDay();
  if (method === "sportsBrowse") await showView("browse");
  const read = api[method], old = method === "sportsDay" ? st.day : st.browse;
  let release;
  api[method] = () => new Promise(resolve => { release = resolve; });
  const refresh = reload();
  api[method] = async () => { throw Error("offline"); };
  await pickSport(old.sport);
  release(old); await refresh;
  checks.push(!!settingsStale() && bodyHtml().includes("Saved settings") && bodyHtml().includes("disabled aria-disabled"));
  api[method] = read;
  await pickSport(old.sport);
  checks.push(!settingsStale());
}
return checks;""")
        self.assertEqual(got, [True] * 4)

    def test_failed_browse_repick_keeps_current_settings_usable(self):
        got = self.run_js("""
await pickDay(); await showView("browse");
api.sportsBrowse = async () => { throw Error("offline"); };
await pickSport(st.sport);
const html = bodyHtml();
return [html.includes("data-retrybrowse"), html.includes("offline"), !html.includes("Saved settings"), !settingsStale()];""")
        self.assertEqual(got, [True] * 4)

    def test_same_day_retry_shows_progress_and_keeps_keyboard_focus(self):
        got = self.run_js("""
await pickDay();
api.sportsDay = async () => { throw Error("offline"); };
await pickDay(st.day.date);
let finish, calls = 0;
api.sportsDay = () => new Promise(resolve => { calls++; finish = resolve; });
globalThis.CSS = { escape: String };
const focused = [];
const retry = { dataset: { retryday: "1" }, attributes: [{name:"data-retryday", value:"1"}],
  closest: q => q === "button" ? retry : null };
document.activeElement = retry;
const body = { innerHTML: bodyHtml(), contains: () => true, querySelectorAll: () => [],
  querySelector(q) {
    if (q.includes("retryday") && this.innerHTML.includes("data-retryday")) return {focus: () => focused.push("retry")};
    if (q.includes("data-date")) return {focus: () => focused.push("day")};
  } };
root = { querySelector: q => q === "#spBody" ? body : null };
const pending = onClick({target: retry});
onClick({target: retry});
const loading = body.innerHTML;
finish(st.day);
await pending;
return [calls, loading.includes("Retrying"), loading.includes('aria-disabled="true"'),
  !body.innerHTML.includes("data-retryday"), focused];""")
        self.assertEqual(got, [1, True, True, True, ["retry", "day"]])

    def test_missing_sports_list_retries_on_direct_browse_and_team_links(self):
        got = self.run_js("""
const checks = [], read = api.sportsDay;
for (const team of [false, true]) {
  reset(); location.hash = "#/sports/browse" + (team ? "?team=t:lee" : "");
  api.sportsDay = async () => { throw Error("offline"); };
  await loadDay(); await follow();
  checks.push(bodyHtml().includes("data-retryday") && bodyHtml().includes("offline"));
  api.sportsDay = async () => ({ ...await read(), sport: team ? "Cricket" : "Unamerican Football" });
  const retry = { dataset: { retryday: "1" }, closest: q => q === "button" ? retry : null };
  await onClick({target: retry});
  checks.push(!bodyHtml().includes("data-retryday") && st.sport === "Unamerican Football" &&
    (team ? st.focus?.data.team.name === "Leeds" : st.browse?.sport === st.sport));
}
return checks;""")
        self.assertEqual(got, [True] * 4)

    def test_failed_picks_keep_the_old_schedule_usable_and_retry_the_requested_sport(self):
        got = self.run_js("""
await pickDay();
const old = st.day;
await pickSport("Cricket");
const retry = { dataset: { retryday: "1" }, closest: q => q === "button" ? retry : null };
await onClick({target: retry});
const html = bodyHtml();
const checks = [st.day === old && st.sport === old.sport, asked.at(-1).endsWith("sport=Cricket"),
  html.includes("Could not load the schedule. Not found") && !html.includes("Saved settings") && !settingsStale()];
await pickDay("2026-12-08");
await search("unknown");
checks.push(!settingsStale() && !bodyHtml().includes("Saved settings") && bodyHtml().includes("Could not load search results. Not found"));
await search("");
const read = api.sportsDay;
api.sportsDay = async () => { throw Error("offline"); };
await reload();
await pickDay("2026-12-09");
checks.push(!!settingsStale() && bodyHtml().includes("Saved settings"));
api.sportsDay = read;
await onClick({target: retry});
return [...checks, !settingsStale() && st.day.date === "2026-12-09"];""")
        self.assertEqual(got, [True] * 6)

    def test_disabled_twin_focuses_the_views_retry_or_stays_in_the_game_panel(self):
        got = self.run_js("""
globalThis.CSS = { escape: String };
const focused = [];
const target = name => ({ focus: () => focused.push(name) });
document.activeElement = { attributes: [{ name: "data-key", value: "x" }] };
const body = { contains: () => true, querySelector: q => q === '[data-key="x"]'
    ? { ...target("disabled"), disabled: true } : target(q) };
for (st.view of ["schedule", "browse", "focus"]) keepFocus(body, () => {});
keepFocus({ ...body, contains: () => false }, () => {});
panel = { body, el: { querySelector: q => target(q) } };
keepFocus(body, () => {});
return focused;""")
        self.assertEqual(got, ["[data-retryday]", "[data-retrybrowse]", "[data-retryfocus]", "[data-close]"])

    def test_failed_search_refresh_keeps_focus_with_the_removed_results(self):
        got = self.run_js("""
globalThis.CSS = { escape: String };
const focused = [];
const target = name => ({ focus: () => focused.push(name) });
for (const source of ["results", "missing", "schedule", "outside"]) {
  let attached = true;
  document.activeElement = { attributes: [{ name: "data-team", value: "club" }],
    closest: q => attached && q === ".sp-results" && source !== "schedule" ? {} : null };
  const body = { contains: () => source !== "outside", querySelector: q => {
    if (!attached && q === "[data-retrysearch]") return target("retry");
    if (q === '[data-team="club"]' && source !== "missing") return target("schedule");
  }};
  keepFocus(body, () => { attached = false; });
}
return focused;""")
        self.assertEqual(got, ["retry", "retry", "schedule"])

    def test_successful_retry_focus_targets(self):
        got = self.run_js("""
globalThis.CSS = { escape: String };
const focused = [];
const target = name => ({ focus: () => focused.push(name) });
root = { querySelector: q => q === "#spQ" ? target("search") : null };
for (const [kind, selector] of [["day", '[data-date][aria-pressed="true"]'], ["day", '[data-tab="schedule"]'],
    ["focus", '.sp-thead [data-tab="browse"]'], ["browse", '[data-sport][aria-current="true"]'], ["search", null]]) {
  const key = "retry" + kind;
  document.activeElement = { dataset: { [key]: "1" }, attributes: [{ name: "data-" + key, value: "1" }] };
  keepFocus({ contains: () => true, querySelector: q => q === selector ? target(kind) : null }, () => {});
}
return focused;""")
        self.assertEqual(got, ["day", "day", "focus", "browse", "search"])

    def test_failed_settings_refresh_warns_and_retries_only_the_failed_view(self):
        got = self.run_js("""
ROUTES["GET /api/sports/search?q=efl"] = { teams: [{ key: "t:other", name: "EFL United" }] };
await pickDay(); await search("efl");
const checks = [];
for (const [which, method] of [["day", "sportsDay"], ["search", "sportsSearch"], ["browse", "sportsBrowse"]]) {
  if (which === "browse") await showView("browse");
  const read = api[method];
  api[method] = async () => { throw Error("<offline>"); };
  await setGuide("league", "l:efl", true);
  const html = bodyHtml();
  checks.push(html.includes("Could not refresh") && html.includes("&lt;offline&gt;") && html.includes("data-retry" + which));
  checks.push(which === "search" ? !html.includes('data-team="t:other"') :
    html.includes('disabled aria-disabled="true"') && html.includes('data-team="t:other"'));
  const button = { dataset: { ["retry" + which]: "1" }, closest: q => q === "button" ? button : null };
  await onClick({target: button});
  checks.push(bodyHtml().includes("Saved settings may be out of date."));
  api[method] = read;
  const before = asked.length;
  const body = { contains: () => false, querySelectorAll: () => [] };
  root = { querySelector: q => q === "#spBody" ? body : null };
  const pending = onClick({target: button});
  checks.push(body.innerHTML?.includes('data-retry' + which + '="1" aria-disabled="true">Retrying...') || false);
  await Promise.all([pending, onClick({target: button})]);
  root = null;
  checks.push(asked.length === before + 1 && !bodyHtml().includes("offline") && !settingsStale());
}
return checks;""")
        self.assertEqual(got, [True] * 15)

    def test_browse_failure_retry_and_navigation(self):
        got = self.run_js("""
await pickDay(); await showView("browse"); await pickSport("Cricket");
const failed = bodyHtml();
const path = "GET /api/sports/browse?sport=Cricket";
ROUTES[path] = { sport: "Cricket", countries: [] };
const retry = { dataset: { retrybrowse: "1" }, closest: q => q === "button" ? retry : null };
const pending = onClick({ target: retry }), loading = bodyHtml();
await pending;
const ready = bodyHtml();
delete ROUTES[path];
await pickSport("Cricket");
const cached = bodyHtml();
const late = pickSport("American Football");
await showView("schedule"); await late;
return [failed.includes("Not found") && failed.includes("data-retrybrowse") && !failed.includes("Loading..."),
        loading.includes('data-retrybrowse="1" aria-disabled="true">Retrying...') && loading.includes("Not found"),
        ready.includes("No Cricket games") && !ready.includes("data-retrybrowse"),
        cached.includes("No Cricket games") && cached.includes("data-retrybrowse"),
        !st.browseError && !bodyHtml().includes("data-retrybrowse")];""")
        self.assertEqual(got, [True] * 5)

    def test_saved_switch_waits_for_the_visible_view_before_redrawing(self):
        got = self.run_js("""
await pickDay(); await showView("browse"); await search("sunder");
const pending = [], draws = [];
draw = () => draws.push(st.view);
api.sportsBrowse = () => new Promise(resolve => pending.push(resolve));
api.sportsTeam = () => new Promise(resolve => pending.push(resolve));
const tick = () => new Promise(resolve => setImmediate(resolve));
const browse = setGuide("league", "l:efl", true);
await tick();
const result = [draws.splice(0)];
pending.shift()(st.browse); await browse;
result.push(draws.splice(0));
const team = ROUTES["GET /api/sports/team?key=t%3Alee"];
const opening = openFocus("team", "t:lee");
pending.shift()(team); await opening;
draws.length = 0;
const focus = setGuide("team", "t:lee", true);
await tick();
result.push(draws.splice(0));
await showView("schedule");
result.push(draws.splice(0));
pending.shift()({...team, in_guide: true}); await focus;
return [...result, st.view, st.focus];""")
        self.assertEqual(got, [[], ["browse"], [], ["schedule"], "schedule", None])

    def test_browse_refresh_survives_schedule_and_focus_but_newer_data_wins(self):
        got = self.run_js("""
await pickDay(); await showView("browse");
const real = fetch, pending = [];
globalThis.fetch = (url, opts) => url.startsWith("/api/sports/browse?")
  ? new Promise(resolve => pending.push(tree => resolve(answer(200, tree)))) : real(url, opts);
const tree = st.browse, filtered = JSON.parse(JSON.stringify(tree));
filtered.countries.shift();
filtered.countries[0].leagues[0].pinned = true;
const result = [];
for (const leave of [() => showView("schedule"), () => openFocus("team", "t:lee")]) {
  const refresh = reload();
  await leave();
  pending.shift()(filtered); await refresh;
  result.push(st.view);
  await showView("browse");
  const html = bodyHtml();
  result.push(html.includes('data-id="fl:l:efl"') && !html.includes("Champions League"));
  const restore = reload();
  pending.shift()(tree); await restore;
}
const older = reload(), newer = reload();
pending.pop()(filtered); await newer;
pending.shift()(tree); await older;
return [...result, bodyHtml().includes("Champions League")];""")
        self.assertEqual(got, ["schedule", True, "focus", True, False])

    def test_browse_repick_during_refresh_survives_tab_change(self):
        got = self.run_js("""
await pickDay(); await showView("browse");
const old = st.browse, fresh = { ...old, countries: [] };
const pending = [];
api.sportsBrowse = () => new Promise(resolve => pending.push(resolve));
const refresh = reload(), pick = pickSport(old.sport);
await showView("schedule");
pending[1](fresh); await pick;
pending[0](old); await refresh;
await showView("browse");
return st.browse.countries;""")
        self.assertEqual(got, [])

    def test_schedule_reload_cancels_pending_browse_until_return(self):
        got = self.run_js("""
await pickDay(); await showView("browse");
const old = st.browse;
let release;
api.sportsBrowse = () => new Promise(resolve => { release = resolve; });
const refresh = reload();
await showView("schedule");
await reload();
const cancelled = !st.browsePending && !st.browse;
release(old); await refresh;
const ignored = !st.browse;
const fresh = { ...old, countries: [] };
api.sportsBrowse = async () => fresh;
await showView("browse");
return [cancelled, ignored, st.browse === fresh];""")
        self.assertEqual(got, [True, True, True])

    def test_browse_failed_refresh_superseding_retry(self):
        got = self.run_js("""
await pickDay(); await showView("browse");
const tree = st.browse;
api.sportsBrowse = async () => { throw Error("Unavailable"); };
await pickSport(tree.sport);
let release;
api.sportsBrowse = () => new Promise(resolve => { release = resolve; });
const retry = loadBrowse(tree.sport);
api.sportsBrowse = async () => { throw Error("Refresh failed"); };
await reload();
release(tree); await retry;
const html = bodyHtml();
await showView("schedule");
api.sportsBrowse = async () => ({ ...tree, countries: [] });
await showView("browse");
return [html.includes("Refresh failed"), html.includes("data-retrybrowse"), st.browse.countries];""")
        self.assertEqual(got, [True, True, []])

    def test_settings_change_while_picking_an_uncached_sport(self):
        got = self.run_js("""
await pickDay(); await showView("browse");
const calls = [], tree = st.browse;
let release;
api.sportsBrowse = (sport, off) => {
  calls.push([sport, off]);
  return new Promise(resolve => { release = resolve; });
};
const pick = pickSport("Cricket"), first = release;
const toggle = setOffseason(true), second = release;
const filter = reload();
release({ sport: "Cricket", countries: [] });
second(tree); first(tree);
await Promise.all([pick, toggle, filter]);
return [calls, st.browse.sport];""")
        self.assertEqual(got, [[["Cricket", False], ["Cricket", True], ["Cricket", True]], "Cricket"])

    def test_only_a_fresh_browse_reload_clears_retry(self):
        got = self.run_js("""
await pickDay(); await showView("browse");
const path = "GET /api/sports/browse?sport=Unamerican%20Football", tree = ROUTES[path];
const real = fetch;
let release;
globalThis.fetch = (url, opts) => path === "GET " + url
  ? new Promise(resolve => { release = () => resolve(answer(200, tree)); }) : real(url, opts);
const late = reload();
globalThis.fetch = real;
delete ROUTES[path];
await pickSport(tree.sport);
release(); await late;
const retry = () => bodyHtml().includes("data-retrybrowse");
const stale = retry();
await reload();
const failed = retry();
ROUTES[path] = tree;
await reload();
return [stale, failed, retry()];""")
        self.assertEqual(got, [True, True, False])

    def test_redraw_keeps_duplicate_controls_in_their_original_node(self):
        got = self.run_js("""
globalThis.CSS = { escape: esc };
const focused = [];
for (const kind of ["fav", "guide", "team", "league", "session", "pin"]) {
  const id = 't:["l","cup","club"]';
  const control = { closest: () => ({ dataset: { id } }),
    attributes: [{ name: "data-" + kind, value: "club" }] };
  document.activeElement = control;
  const twin = '[data-' + kind + '="club"]';
  const row = { querySelector: q => q === twin && { focus: () => focused.push(kind) } };
  let pinned = false;
  const body = { contains: a => a === control, querySelector: q => {
    if (q === '.sp-node[data-id="' + esc(id) + '"]') return row;
    if (q === twin) return { focus: () => focused.push(pinned ? "favorite" : kind) };
  }};
  keepFocus(body, () => { pinned = true; });
}
return focused;""")
        self.assertEqual(got, ["fav", "guide", "team", "league", "session", "pin"])

    def test_a_failed_reload_after_saving_the_limit_keeps_the_new_limit(self):
        # The save answers the new counter; the day request that follows it fails. What was saved is the server's,
        # so the page must not put the old day's 100 back beside it.
        got = self.run_js("""await pickDay(undefined);
const real = globalThis.fetch;
let failDays = false;
globalThis.fetch = async (url, opts = {}) => {
  if (String(url) === "/api/sports/limit") {
    const limit = JSON.parse(opts.body).limit;
    return { ok: true, status: 200, statusText: "", text: async () => JSON.stringify({ limit, counter: { used: 12, limit } }) };
  }
  if (failDays && String(url).startsWith("/api/sports/day")) throw new Error("offline");
  return real(url, opts);
};
const input = { value: "3" };
failDays = true;
await saveLimit(input);
return { counter: st.counter, html: bodyHtml(), input: input.value };""")
        self.assertEqual(got["counter"], {"used": 12, "limit": 3})
        self.assertIn("game channels today", got["html"])
        self.assertIn('<span class="num">3</span> game channels today', got["html"])
        self.assertEqual(str(got["input"]), "3")     # the box keeps the number the server took

    def test_the_limit_box_shows_the_servers_limit(self):
        got = self.run_js("""await pickDay(undefined);
return bodyHtml();""")
        self.assertIn('data-limit value="100" aria-label="Game channels a day"', got)

    def test_the_counter_warns_when_no_lineup_lists_game_channels(self):
        got = self.run_js("""return { plain: counterHtml({ used: 2, limit: 50 }), warn: counterHtml({ used: 2, limit: 50, unlisted: true }) };""")
        self.assertNotIn("No lineup", got["plain"])
        self.assertIn("No lineup lists game channels", got["warn"])

    def test_a_failed_fill_is_not_asked_again_by_a_redraw(self):
        # A redraw loads each open node with retry false. Only
        # the user's own toggle, or the Retry button, asks again after a failure (a key the server answers 404).
        got = self.run_js("""await pickDay(undefined); await showView("browse");
const count = () => asked.filter((a) => a.includes("key=t%3Agone") || a.includes("key=l%3Agone")).length;
await fillTeam("t:gone"); await fillLeague("l:gone"); const first = count();
await fillTeam("t:gone", false); await fillLeague("l:gone", false); const redraw = count();
await fillTeam("t:gone"); await fillLeague("l:gone"); return { first, redraw, retry: count() };""")
        self.assertEqual(got, {"first": 2, "redraw": 2, "retry": 4})

    def test_browse_search_opens_a_collapsed_sport_only_for_matches(self):
        got = self.run_js("""
await pickDay(); await showView("browse"); st.open.delete("sport");
const expanded = () => bodyHtml().includes('data-id="sport" data-open');
await search("leeds"); const match = expanded();
ROUTES["GET /api/sports/browse?sport=Cricket"] = { sport: "Cricket", countries: [] };
const loading = pickSport("Cricket"), stale = bodyHtml().includes('data-id="c:England"');
await loading; const empty = expanded();
await pickSport("Unamerican Football"); const back = expanded();
await search(""); return [match, stale, empty, back, expanded()];""")
        self.assertEqual(got, [True, False, False, True, False])

    def test_browse_tree_and_open_at_a_league(self):
        got = self.run_js("""await pickDay(undefined); await showView("browse"); const closed = bodyHtml();
st.open.add("c:England"); st.open.add("l:l:efl"); await fillLeague("l:efl"); const opened = bodyHtml();
await fillTeam("t:lee"); return { closed, opened, team: bodyHtml(), asked };""")
        closed = got["closed"]
        self.assertLess(closed.index("International"), closed.index("England"))
        self.assertRegex(closed, r'<div class="sp-head">.*<b class="sp-name">Unamerican Football</b>.*data-pin="Unamerican Football" aria-pressed="true"')
        self.assertNotIn('data-guide="sport"', closed)               # a sport only pins
        self.assertNotIn('data-id="c:England" data-open', closed)         # countries start closed
        opened = got["opened"]
        self.assertIn('aria-selected="true">Browse<', opened)
        self.assertIn('data-id="c:England" data-open', opened)
        self.assertIn('data-id="l:l:efl" data-open data-row="l:efl"', opened)
        # the name alone on its line on a phone (full name on hover); the kind, count and switch together after it
        self.assertRegex(opened, r'<span class="sp-name" title="EFL Championship"><button type="button" class="sp-link" data-league="l:efl">EFL Championship</button></span><span class="sp-end">'
                                 r'<button type="button" class="sp-pin" data-fav="league" data-key="l:efl" aria-pressed="false" aria-label="Pin EFL Championship"[^>]*>.*?</button><span class="sp-kind">league</span><span[^>]*>10 games</span><label class="switch sp-switch".*?</label></span>')
        self.assertRegex(opened, r'<span class="sp-name" title="Leeds"><button type="button" class="sp-link" data-team="t:lee">Leeds</button></span><span class="sp-end"><button type="button" class="sp-pin" data-fav="team"[^>]*>.*?</button><span[^>]*>3 games</span>'
                                 r'<label class="switch sp-switch"[^>]*>.*?data-key="t:lee".*?</label></span>')
        self.assertIn("10 games", opened)
        self.assertIn('data-guide="league" data-key="l:efl"', opened)
        self.assertIn('data-id="t:[&quot;l&quot;,&quot;l:efl&quot;,&quot;t:lee&quot;]" data-fill="t:lee"', opened)
        self.assertIn('data-guide="team" data-key="t:lee"', opened)
        self.assertIn("GET /api/sports/team?key=t%3Alee", got["asked"])  # a team opens in place to its games
        self.assertIn("Arsenal v. Bournemouth", got["team"])

    def test_an_opened_league_lists_its_games_also_without_teams(self):
        got = self.run_js("""st.browse = { sport: "Combat", countries: [{ country: "United States", leagues: [
  { key: "l:wwe", name: "WWE", kind: "league", in_guide: false, games: 1, teams: [] }] }] };
st.view = "browse"; st.open.add("c:United States"); st.open.add("l:l:wwe"); const loading = bodyHtml();
await fillLeague("l:wwe"); await fillLeague("l:efl"); const g = findGame("g9")?.title;
st.browse.countries[0].leagues.push(BROWSE_EFL); st.open.add("l:l:efl");
return { loading, html: bodyHtml(), g, asked };""".replace("BROWSE_EFL", json.dumps(BROWSE["countries"][1]["leagues"][0])))
        self.assertIn('data-fill-league="l:wwe"', got["loading"])
        self.assertIn("GET /api/sports/league?key=l%3Awwe", got["asked"])
        html = got["html"]
        self.assertIn('data-game="g9"', html)                       # the show itself, opening the game panel
        self.assertIn("WWE Raw", html)
        self.assertEqual(got["g"], "WWE Raw")
        self.assertNotIn("No teams listed", html)
        self.assertNotIn("sp-comp", html.split('data-id="l:l:efl"')[0])   # the league names the competition
        efl = html.split('data-id="l:l:efl"')[1]
        self.assertLess(efl.index('data-game="g2"'), efl.index("Clubs"))   # games first, then its clubs
        self.assertIn('data-fill="t:lee"', efl)
        self.assertIn('data-league="l:wwe">WWE</button>', html)     # a name opens it alone

    def test_pinned_leagues_and_clubs_come_first(self):
        got = self.run_js("""const d = ROUTES["GET /api/sports/day"];
d.leagues = [{ ...d.leagues[0], key: "l:one", name: "League One", pinned: false }, { ...d.leagues[0], pinned: true }];
d.clubs = [{ key: "t:lee", name: "Leeds", logo: "", pinned: true, in_guide: false, games: [GAME_NONE] }];
await pickDay(undefined); const day = bodyHtml();
const b = ROUTES["GET /api/sports/browse?sport=Unamerican%20Football"];
b.countries[1].leagues[0].pinned = true; b.countries[1].leagues[0].teams[0].pinned = true;
await showView("browse"); const browse = bodyHtml();
await favorite("team", "t:sun", true);
return { day, browse, asked };""".replace("GAME_NONE", json.dumps(GAME_NONE)))
        day = got["day"]
        at = [day.index(x) for x in ("Favorites", 'data-id="k:t:lee"', 'data-id="s:l:efl"', ">Leagues<", 'data-id="s:l:one"')]
        self.assertEqual(at, sorted(at))                             # pinned clubs and leagues, then the rest
        self.assertIn('data-fav="league" data-key="l:efl" aria-pressed="true" aria-label="Unpin EFL Championship"', day)
        self.assertIn('data-fav="league" data-key="l:one" aria-pressed="false"', day)
        browse = got["browse"]
        fav = browse.split('data-id="favorites"')[1].split('data-id="c:International"')[0]
        self.assertIn('data-id="fl:l:efl"', fav)
        self.assertIn('data-id="ft:t:lee"', fav)
        self.assertLess(browse.index('data-id="favorites"'), browse.index('data-id="c:International"'))
        self.assertIn('POST /api/sports/pin {"kind":"team","key":"t:sun","pinned":true}', got["asked"])
        self.assertEqual(got["asked"][-1], "GET /api/sports/browse?sport=Unamerican%20Football")   # shown again

    def test_off_season_is_off_by_default_and_the_toggle_lists_the_rest_marked(self):
        got = self.run_js("""const b = ROUTES["GET /api/sports/browse?sport=Unamerican%20Football"];
ROUTES["GET /api/sports/browse?sport=Unamerican%20Football&offseason=1"] = { ...b, countries: [...b.countries,
  { country: "United States", leagues: [{ key: "l:nwsl", name: "NWSL", kind: "league", in_guide: false, games: 0, teams: [] }] }] };
ROUTES["GET /api/sports/day?date=2026-12-06&sport=Unamerican%20Football&offseason=1"] = { ...ROUTES["GET /api/sports/day"],
  sports: [...ROUTES["GET /api/sports/day"].sports, { sport: "Handball", pinned: false, games: 0 }] };
await pickDay(undefined); await showView("browse"); const off = bodyHtml(), before = [...asked];
const r = await onChange({ target: { dataset: { offseason: "" }, checked: true } });
const on = bodyHtml(); await search("nwsl");
return { off, before, on, r, asked };""")
        self.assertTrue(all("offseason" not in a for a in got["before"]))     # off by default
        self.assertNotIn("NWSL", got["off"])
        self.assertTrue(got["r"])
        self.assertIn("GET /api/sports/day?date=2026-12-06&sport=Unamerican%20Football&offseason=1", got["asked"])
        self.assertIn("GET /api/sports/browse?sport=Unamerican%20Football&offseason=1", got["asked"])
        self.assertIn("GET /api/sports/search?q=nwsl&offseason=1", got["asked"])   # search follows the toggle
        on = got["on"]
        self.assertRegex(on, r'data-league="l:nwsl">NWSL</button>.*?title="No games in the next 14 days">Off-season<')
        self.assertIn('data-sport="Handball"', on)
        alone = self.run_js('return focusHtml({ kind: "league", key: "l:wnba", data: { league: { key: "l:wnba", name: "WNBA", sport: "Basketball", country: "United States", kind: "league" }, teams: [], games: [] } });')
        self.assertIn(">Off-season<", alone)                         # alone from the address, whatever the toggle
        self.assertIn("No games in the next 14 days.", alone)

    def test_browse_shows_the_off_season_switch_itself(self):
        # Following a league with no games in the next 14 days must not need the Filters menu: Browse
        # carries the Off-season switch, and says what it does while it is off.
        got = self.run_js("""await pickDay(undefined); await showView("browse");
return bodyHtml();""")
        self.assertIn('data-offseason', got)
        self.assertIn("Off-season", got)
        self.assertIn("no games in the next 14 days are hidden", got)

    def test_a_redraw_keeps_the_keyboard_on_its_switch_and_both_off_season_switches_agree(self):
        got = self.run_js("""
globalThis.CSS = { escape: (s) => s };
let asked_for = null, focused = false;
const control = { attributes: [{ name: "data-offseason", value: "" }, { name: "title", value: "x" }] };
document.activeElement = control;
keepFocus({ contains: (a) => a === control, querySelector: (q) => { asked_for = q; return { focus: () => { focused = true; } }; } }, () => {});
return { asked_for, focused, source: setOffseason.toString() };""")
        self.assertEqual(got["asked_for"], '[data-offseason=""]')
        self.assertTrue(got["focused"])
        self.assertIn("drawFilter()", got["source"])

    def test_a_tapped_date_is_selected_before_its_games_answer(self):
        got = self.run_js("""await pickDay(undefined);
const real = globalThis.fetch; let go;
globalThis.fetch = async (url, o) => { await new Promise((r) => { go = r; }); return real(url, o); };
const p = pickDay("2026-12-09"), during = bodyHtml();
go(); await p;
return { during, after: bodyHtml() };""")
        self.assertRegex(got["during"], r'data-date="2026-12-09" aria-pressed="true"')
        self.assertRegex(got["during"], r'data-date="2026-12-06" aria-pressed="false"')
        self.assertIn("Loading...", got["during"])
        self.assertRegex(got["after"], r'data-date="2026-12-09" aria-pressed="true"')
        self.assertNotIn("Loading...", got["after"])

    def test_filter_menu(self):
        dims = {d: {"mode": "all", "items": []} for d in ("sports", "regions", "countries", "leagues", "teams")}
        filt = {"filter": {**dims, "regions": {"mode": "never", "items": ["Europe"]}}, "names": {},
                "sports": ["Hockey", "Unamerican Football"], "regions": ["Europe", "Asia", "International"],
                "countries": [{"country": "England", "region": "Europe"}, {"country": "Japan", "region": "Asia"}]}
        got = self.run_js("""ROUTES["GET /api/sports/filter"] = %s;
ROUTES["GET /api/sports/search?q=leed&offseason=1&all=1"] = { leagues: [], teams: [{ key: "t:lee", name: "Leeds", sport: "Unamerican Football", country: "England" }] };
const real = globalThis.fetch;
const saved = ROUTES["GET /api/sports/filter"].filter;     // the server applies each change to what it has
globalThis.fetch = async (url, opts = {}) => {
  if (url !== "/api/sports/filter" || opts.method !== "POST") return real(url, opts);
  asked.push(`POST ${url} ${opts.body}`);
  const b = JSON.parse(opts.body), d = saved[b.dimension];
  await new Promise((r) => setTimeout(r, 5));
  if (b.mode) d.mode = b.mode;
  if (b.item) d.items = [...d.items.filter((x) => x !== b.item), ...(b.on ? [b.item] : [])];
  return answer(200, { filter: JSON.parse(JSON.stringify(saved)) });
};
await pickDay(undefined); await toggleFilter(); const first = filterHtml(st.filter);
await onChange({ target: { dataset: { dim: "teams", mode: "only" } } }); const teams = filterHtml(st.filter);
await pickSearch("teams", "leed"); const found = picksHtml(st.filter, "teams");
await onChange({ target: { dataset: { pick: "teams", item: "t:lee" }, checked: true } }); const picked = filterHtml(st.filter);
st.pickQ.countries = "jap"; const countries = picksHtml({ ...st.filter, filter: { ...st.filter.filter, countries: { mode: "only", items: [] } } }, "countries");
await unpick("teams", "t:lee");
await Promise.all([pick("regions", "Asia", true), pick("regions", "International", true)]);   // quick clicks
return { first, teams, found, picked, countries, asked, regions: st.filter.filter.regions.items };""" % json.dumps(filt))
        first = got["first"]
        self.assertIn("Off-season", first)                           # the switch lives in the menu
        self.assertIn("A pinned sport, league or club the filter hides stays hidden.", first)
        self.assertIn('data-dim="regions" data-mode="never" checked', first)
        self.assertIn('data-pick="regions" data-item="Europe" checked', first)
        self.assertIn('aria-label="Remove Europe"', first)
        self.assertNotIn('data-picks="teams"', first)                # Show all: no picker
        self.assertEqual([x for x in got["asked"] if "filter" in x][:2], [
            "GET /api/sports/filter", 'POST /api/sports/filter {"dimension":"teams","mode":"only"}'])
        self.assertIn('data-pickq="teams"', got["teams"])
        self.assertIn("Type to search.", got["teams"])
        self.assertIn("GET /api/sports/search?q=leed&offseason=1&all=1", got["asked"])   # past the filter
        self.assertIn("Leeds <span class=\"faint small\">Unamerican Football · England</span>", got["found"])
        self.assertIn('POST /api/sports/filter {"dimension":"teams","item":"t:lee","on":true}', got["asked"])
        self.assertIn('aria-label="Remove Leeds"', got["picked"])    # the picked team by its name
        self.assertIn("Japan", got["countries"])
        self.assertNotIn("England", got["countries"])
        self.assertIn('POST /api/sports/filter {"dimension":"teams","item":"t:lee","on":false}', got["asked"])   # unpicked
        self.assertEqual(sorted(got["regions"]), ["Asia", "Europe", "International"])     # no click lost
        self.assertIn("GET /api/sports/day?date=2026-12-06&sport=Unamerican%20Football", got["asked"])   # the view again

    def test_justwatch_partial_failure_keeps_the_count_without_rpc_details(self):
        got = self.run_js("""return statusHtml({ sources: {
  justwatch: "ok, 2 days not answered (JustWatch answered resolver rpc error: Unavailable)"
} });""")
        self.assertIn("JustWatch: Could not refresh 2 days", got)
        self.assertNotIn("resolver", got)

    def test_justwatch_raw_failure_keeps_only_the_http_status(self):
        got = self.run_js("""return statusHtml({ sources: {
  justwatch: "JustWatch answered HTTP 502: resolver rpc error: Unavailable"
} });""")
        self.assertIn("JustWatch: Could not refresh the schedule (HTTP 502)", got)
        self.assertNotIn("resolver", got)
        self.assertNotIn("Unavailable", got)

    def test_disclosure_toggles_and_retry_uses_the_rows_full_key(self):
        got = self.run_js("""
await pickDay(undefined); await showView("browse");
const row = { dataset: { id: "l:l:efl", fillLeague: "l:efl" },
  toggleAttribute() { return this.open = !this.open; } };
const btn = { setAttribute(k, v) { this[k] = v; } };
const head = { parentElement: row, querySelector: () => btn, nextElementSibling: {} };
const click = () => {
  onClick({target: { closest: s => s === ".sp-head" ? head : null }});
  return [btn["aria-expanded"], head.nextElementSibling.hidden, st.open.has(row.dataset.id)];
};
const path = "GET /api/sports/league?key=l%3Aefl", league = ROUTES[path];
delete ROUTES[path];
const open = click(), loading = bodyHtml();
await Promise.all([loadNode(row, false), loadNode(row, false)]);
const failed = bodyHtml();
ROUTES[path] = league;
const retry = { dataset: { retryfill: "1" }, closest: () => row };
await onClick({ target: { closest: s => s === "button" ? retry : null } });
const success = bodyHtml();
return { open, closed: click(), loading, failed, success, reads: asked.slice(2) };""")
        self.assertEqual(got["open"], ["true", False, True])
        self.assertEqual(got["closed"], ["false", True, False])
        self.assertRegex(got["loading"], r'data-fill-league="l:efl".*?Loading\.\.\.')
        self.assertIn("Not found", got["failed"])
        self.assertIn(">Retry</button>", got["failed"])
        self.assertNotIn(">Retry</button>", got["success"])
        self.assertIn('data-fill="t:lee"', got["success"])
        self.assertEqual(got["reads"], ["GET /api/sports/league?key=l%3Aefl"] * 2)

    def test_sport_starts_open_and_stays_collapsed_across_redraws(self):
        got = self.run_js("""
await pickDay(); await showView("browse");
const row = { dataset: { id: "sport" }, toggleAttribute: () => false };
const head = { parentElement: row, querySelector: () => ({ setAttribute() {} }), nextElementSibling: {} };
const expanded = () => bodyHtml().includes('data-id="sport" data-open');
const first = expanded();
onClick({ target: { closest: s => s === ".sp-head" ? head : null } });
await reload();
return [first, expanded()];""")
        self.assertEqual(got, [True, False])

    def test_browse_announces_only_visible_errors_and_keeps_them_during_retry(self):
        got = self.run_js(r"""
await pickDay(); await showView("browse");
const league = st.browse.countries[1].leagues[0];
league.pinned = true;
const live = {textContent: ""};
let hidden = true;
const body = { querySelectorAll(q) {
  if (q !== "[data-retry-message]") return [];
  return Array.from(this.innerHTML.matchAll(/<span data-retry-message>([^<]+)<\/span>/g),
    m => ({textContent: m[1], closest: sel => sel === "[hidden]" && hidden}));
} };
root = { querySelector: q => q === "#spBody" ? body : q === "#spErrors" ? live : null };
const checks = [];
for (const [cache, key, load, apiKey] of [
    [st.leagues, league.key, fillLeague, "sportsLeague"], [st.teams, "t:lee", fillTeam, "sportsTeam"]]) {
  hidden = true;
  cache[key] = {error: "Offline"};
  draw();
  checks.push(live.textContent === "");
  hidden = false;
  draw();
  checks.push(live.textContent === "Offline");
  const reads = [];
  api[apiKey] = () => new Promise((resolve, reject) => reads.push({resolve, reject}));
  const retry = load(key);
  load(key);
  checks.push(reads.length === 1 && live.textContent === "" && body.innerHTML.includes("Offline")
    && body.innerHTML.includes('aria-disabled="true">Retrying...'));
  reads.shift().reject(new Error("Offline"));
  await retry;
  checks.push(live.textContent === "Offline");
  const again = load(key);
  reads.shift().resolve({games: []});
  await again;
  checks.push(live.textContent === "");
}
return checks;""")
        self.assertEqual(got, [True] * 10)

    def test_retry_focus_distinguishes_favorites_and_repeated_clubs(self):
        got = self.run_js("""
await pickDay(); await showView("browse");
const league = st.browse.countries[1].leagues[0];
league.pinned = league.teams[0].pinned = true;
st.leagues[league.key] = { games: [] };
st.teams["t:lee"] = st.leagues["l:ucl"] = { error: "Offline" };
const ids = () => [...bodyHtml().matchAll(/data-retryfill="([^"]+)"/g)].map(m => m[1]);
return [ids(), ids()];""")
        self.assertEqual(got[0], got[1])
        self.assertEqual(len(set(got[0])), 4)

    def test_repeated_club_keeps_focus_through_retry_draws(self):
        got = self.run_js("""
await pickDay(); await showView("browse");
const country = st.browse.countries[1], league = country.leagues[0];
country.leagues.push({ ...league, key: "l:cup" });
st.leagues[league.key] = st.leagues["l:cup"] = { games: [] };
st.teams["t:lee"] = { error: "Offline" };
for (const key of ["c:England", "l:l:efl", "l:l:cup"]) st.open.add(key);
// Replace the controls on every draw and resolve focus selectors in document order.
globalThis.CSS = { escape: esc };
let buttons;
const body = {
  set innerHTML(html) {
    if (this.contains(document.activeElement)) document.activeElement = null;
    buttons = [...html.matchAll(/data-(toggle|retryfill)="([^"]+)"/g)].map(([, kind, raw]) => {
      const value = raw.replaceAll("&quot;", '"');
      return { selector: `[data-${kind}="${raw}"]`, dataset: { [kind]: value },
        attributes: [{ name: "data-" + kind, value }], focus() { document.activeElement = this; } };
    });
  },
  contains: a => buttons?.includes(a),
  querySelector: q => buttons.find(b => b.selector === q),
  querySelectorAll: () => []
};
root = { querySelector: q => q === "#spBody" ? body : null };
draw();
const retries = () => buttons.filter(b => b.dataset.retryfill);
const id = retries()[1].dataset.retryfill;
const toggle = () => buttons.find(b => b.dataset.toggle === id);
st.open.add(id);
toggle().focus();
draw();
const opened = [...bodyHtml().matchAll(/data-open data-fill="t:lee"/g)].length;
const checks = [opened, document.activeElement === toggle()];
const path = "GET /api/sports/team?key=t%3Alee", data = ROUTES[path];
delete ROUTES[path];
retries()[1].focus();
const pending = fillTeam("t:lee");
checks.push(document.activeElement === retries()[1]);
await pending;
checks.push(document.activeElement === retries()[1]);
const again = fillTeam("t:lee");
buttons[0].focus();
await again;
checks.push(document.activeElement === buttons[0]);
ROUTES[path] = data;
retries()[1].focus();
await fillTeam("t:lee");
return [...checks, document.activeElement === toggle()];""")
        self.assertEqual(got, [1, True, True, True, True, True])

    def test_late_filter_focus_and_offseason_reload_leave_next_visit_alone(self):
        got = self.run_js("""
await pickDay(); await showView("browse");
ROUTES["GET /api/sports/filter"] = { sports: ["Cricket"] };
const pending = [toggleFilter(), openFocus("team", "t:lee"), setOffseason(true)];
unmount(); reset();
st.filterOpen = true;
st.browse = { sport: "Unamerican Football", countries: [] };
st.teams = { newTeam: { games: [] } };
let draws = 0;
drawFilter = draw = () => draws++;
await Promise.all(pending);
return [st.filter, st.focus, st.offseason, st.browse.countries, Object.keys(st.teams), draws];""")
        self.assertEqual(got, [None, None, False, [], ["newTeam"], 0])

    def test_pending_reads_do_not_land_after_leaving(self):
        got = self.run_js("""
const reads = [fillTeam("t:lee"), fillTeam("t:lee", false), fillLeague("l:efl"),
  pickDay(), loadBrowse("Unamerican Football"), search("sunder")];
unmount(); reset();
await Promise.all(reads);
return [asked.length, st.day, st.browse, st.found, st.teams, st.leagues];""")
        self.assertEqual(got, [5, None, None, None, {}, {}])

    def test_full_and_partial_failures_keep_useful_details(self):
        got = self.run_js("""return statusHtml({ sources: {
  espn: "ok, 1 day not answered (HTTP 503)", thesportsdb: "not answered (Timeout)",
  justwatch: "not answered (resolver rpc error: Unavailable)", other: "not answered"
} });""")
        self.assertIn("Could not refresh 1 day (HTTP 503)", got)
        self.assertIn("Could not refresh the schedule (Timeout)", got)
        self.assertIn("JustWatch: Could not refresh the schedule", got)
        self.assertIn("other: Could not refresh the schedule", got)
        self.assertNotIn("not answered", got)
        self.assertNotIn("resolver", got)

    def test_disclosure_is_separate_from_row_actions(self):
        html = self.run_js("""await pickDay(undefined); const day = bodyHtml();
await showView("browse"); await fillLeague("l:efl"); return day + bodyHtml();""")
        self.assertNotIn("<summary", html)
        self.assertRegex(html, r'class="sp-toggle"[^>]+aria-label="Toggle EFL Championship" aria-expanded="false">[^<]*<svg.*?</button><span class="sp-name"><button')
        controls = re.findall(r'aria-controls="(sp-kids-\d+)"', html)
        self.assertTrue(controls)
        self.assertCountEqual(controls, re.findall(r'id="(sp-kids-\d+)" class="sp-kids"', html))
        self.assertEqual(len(controls), len(set(controls)))
        self.assertIn('class="sp-kids" hidden', html)

    def test_status_line_is_quiet_text_by_the_counter(self):
        # the day's answer carries the status: no other request on load
        status = {"state": "ready", "refreshed_at": NOW - 600, "sources": {"espn": "ok", "justwatch": "off", "thesportsdb": "HTTP 503"}}
        got = self.run_js("""ROUTES["GET /api/sports/day"].status = %s;
await pickDay(undefined); return { html: bodyHtml(), asked };""" % json.dumps(status))
        self.assertEqual(got["asked"], ["GET /api/sports/day"])
        self.assertIn('game channels today<span class="sp-status">Updated 10 min ago · TheSportsDB: HTTP 503</span></span>', got["html"])
        self.assertNotIn("badge-bad", got["html"].split("sp-status")[1].split("</span>")[0])
        self.assertNotIn("sp-status", self.run_js("await pickDay(undefined); return bodyHtml();"))   # none sent: nothing shown
        self.assertIn("Building the sports index...", self.run_js('return statusHtml({ state: "building", sources: {} });'))

    def test_empty_index(self):
        self.assertIn("No games yet", self.run_js("st.day = { sports: [] }; return bodyHtml();"))


if __name__ == "__main__":
    unittest.main()
