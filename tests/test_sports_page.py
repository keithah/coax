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
             "badge": None, "sources": []}
GAME_FC = {"key": "g1", "start": NOW + 3600, "stop": NOW + 10800, "title": "Arsenal v. Bournemouth",
           "league": {"key": "l:epl", "name": "Premier League"}, "teams": [],
           "badge": "fastchannels",
           "sources": [{"provider": "FastChannels", "provider_kind": "fastchannels", "name": "Peacock 1", "why": "broadcaster Peacock"},
                       {"provider": "My IPTV", "provider_kind": "iptv", "name": "EPL 03", "why": "event slot"}]}
SPORTS = {"status": {"state": "ready", "refreshed_at": NOW - 600,
                     "sources": {"espn": "ok", "justwatch": "HTTP 503", "thesportsdb": "off"}},
          "sports": [{"sport": "American Football", "games": 3, "countries": [
                         {"country": "International", "games": 1, "leagues": [{"key": "l:nflint", "name": "NFL International", "kind": "league", "logo": "", "games": 1}]},
                         {"country": "USA", "games": 2, "leagues": [{"key": "l:nfl", "name": "NFL", "kind": "league", "logo": "", "games": 2}]}]},
                     {"sport": "Unamerican Football", "games": 12, "countries": [
                         {"country": "International", "games": 2, "leagues": [{"key": "l:ucl", "name": "Champions League", "kind": "cup", "logo": "", "games": 2}]},
                         {"country": "England", "games": 10, "leagues": [{"key": "l:efl", "name": "EFL Championship", "kind": "league", "logo": "", "games": 10}]}]}]}
LEAGUE = {"league": {"key": "l:efl", "name": "EFL Championship", "sport": "Unamerican Football", "country": "England", "kind": "league", "logo": ""},
          "teams": [{"key": "t:lee", "name": "Leeds", "logo": "", "games": 2}, {"key": "t:sun", "name": "Sunderland", "logo": "", "games": 1}],
          "games": [GAME_NONE]}
TEAM = {"team": {"key": "t:lee", "name": "Leeds", "sport": "Unamerican Football", "country": "England", "logo": ""},
        "games": [GAME_NONE, GAME_FC]}
FOUND = {"leagues": [], "teams": [{"key": "t:sun", "name": "Sunderland", "sport": "Unamerican Football", "country": "England",
                                  "league_names": ["EFL Championship", "FA Cup"]}]}
ROUTES = {"/api/sports": SPORTS, "/api/sports/league?key=l%3Aefl": LEAGUE, "/api/sports/team?key=t%3Alee": TEAM,
          "/api/sports/search?q=sunder": FOUND, "/api/sports/search?q=zzz": {"leagues": [], "teams": []}}


def read(*path):
    with open(os.path.join(WEB, *path), encoding="utf-8") as f:
        return f.read()


def plain(source):
    """A module as plain script: without its imports and exports."""
    return re.sub(r"^export ", "", re.sub(r"^import .*?;\n", "", source, flags=re.M | re.S), flags=re.M)


@unittest.skipUnless(NODE, "node is not installed")
class SportsPageTests(unittest.TestCase):
    def run_js(self, body):
        script = """
globalThis.document = { addEventListener() {} };
globalThis.location = { href: "", pathname: "/", hash: "#/sports" };
const ROUTES = %s;
const asked = [];
globalThis.fetch = async (url) => { asked.push(url); const hit = ROUTES[url];
  return { ok: !!hit, status: hit ? 200 : 404, statusText: "", text: async () => JSON.stringify(hit || { error: "No such league" }) }; };
%s
%s
%s
Date.now = () => %d;
(async () => { %s })().then((v) => { console.log(JSON.stringify(v)); process.exit(0); }, (e) => { console.error(e); process.exit(1); });
""" % (json.dumps(ROUTES), plain(read("ui.js")), plain(read("api.js")), plain(read("pages", "sports.js")), NOW * 1000, body)
        out = subprocess.run([NODE, "-"], input=script, capture_output=True, text=True, timeout=30, env={**os.environ, "TZ": "America/New_York"})
        if out.returncode:
            raise AssertionError(out.stderr)
        return json.loads(out.stdout)

    def tree(self):
        return self.run_js("const d = await api.sports(); return treeHtml(d.sports);")

    def test_tree_keeps_server_order_and_fixed_labels(self):
        html = self.tree()
        self.assertLess(html.index("American Football"), html.index("Unamerican Football"))
        self.assertLess(html.index("Champions League"), html.index("EFL Championship"))   # International first
        self.assertIn("10 this week", html)
        self.assertIn('data-league="l:efl"', html)
        self.assertNotIn("Soccer", html)

    def test_second_league_shows_no_stray_index(self):
        # leagues.map(leagueRowHtml) passed the row index as the "where" text: "English League One 1"
        html = self.run_js('return treeHtml([{sport: "S", games: 2, countries: [{country: "England", games: 2, leagues: ['
                           '{key: "a", name: "A", kind: "league", logo: "", games: 1}, '
                           '{key: "b", name: "B", kind: "league", logo: "", games: 1}]}]}]);')
        self.assertNotIn('<span class="faint small">1</span>', html)

    def test_status_shows_refresh_and_only_real_errors(self):
        html = self.run_js("const d = await api.sports(); return statusHtml(d.status);")
        self.assertIn("Updated 10 min ago", html)
        self.assertIn("JustWatch: HTTP 503", html)
        self.assertNotIn("ESPN", html)
        self.assertNotIn("TheSportsDB", html)        # off is not an error
        self.assertIn("Building", self.run_js('return statusHtml({state: "building", refreshed_at: null, sources: {}});'))
        self.assertIn("Not refreshed yet", self.run_js('return statusHtml({state: "ready", refreshed_at: null, sources: {}});'))

    def test_game_badges(self):
        none = self.run_js("return gameHtml(%s);" % json.dumps(GAME_NONE))
        self.assertIn("Leeds at Sunderland", none)
        self.assertIn("EFL Championship", none)
        self.assertRegex(none, r'class="badge badge-bad" data-src[^>]*>No source<')
        self.assertIn("5:00 PM", none)               # local start time
        fc = self.run_js("return gameHtml(%s);" % json.dumps(GAME_FC))
        self.assertRegex(fc, r'class="badge badge-ok" data-src[^>]*>FastChannels<')
        self.assertRegex(fc, r"<ol class=\"sp-pop\"><li><b>FastChannels</b> Peacock 1 .*broadcaster Peacock.*<li><b>My IPTV</b> EPL 03")
        self.assertNotIn("http", fc)

    def test_badge_tap_toggles_the_source_list(self):
        got = self.run_js("""const cls = new Set(); const attrs = {};
const btn = { getAttribute: (k) => attrs[k] ?? null, setAttribute: (k, v) => { attrs[k] = v; },
  parentElement: { classList: { toggle: (c, on) => on ? cls.add(c) : cls.delete(c) } } };
toggleSources(btn); const first = [attrs["aria-expanded"], cls.has("open")];
toggleSources(btn); return [first, [attrs["aria-expanded"], cls.has("open")]];""")
        self.assertEqual(got, [["true", True], ["false", False]])

    def test_opening_a_league_then_a_team_fetches_each_once(self):
        got = self.run_js("""const kids = (k) => ({ innerHTML: "" });
const node = (ds) => { const k = kids(); return { dataset: ds, kids: k, querySelector: () => k }; };
const l = node({ league: "l:efl" }); await fill(l); await fill(l);
const t = node({ team: "t:lee" }); await fill(t);
const bad = node({ league: "l:nope" }); await fill(bad);
return { asked, league: l.kids.innerHTML, team: t.kids.innerHTML, bad: bad.kids.innerHTML };""")
        self.assertEqual(got["asked"], ["/api/sports/league?key=l%3Aefl", "/api/sports/team?key=t%3Alee", "/api/sports/league?key=l%3Anope"])
        self.assertIn('data-team="t:lee"', got["league"])
        self.assertIn("Next 7 days", got["league"])
        self.assertIn("Arsenal v. Bournemouth", got["team"])      # every competition
        self.assertIn("Leeds at Sunderland", got["team"])
        self.assertIn("No such league", got["bad"])

    def test_search_asks_the_server_and_draws_only_the_newest_answer(self):
        got = self.run_js("""const ans = await api.sportsSearch("sunder");
const real = globalThis.fetch;   // the older search answers last
globalThis.fetch = async (u) => { if (u.includes("zzz")) await new Promise((r) => setTimeout(r, 50)); return real(u); };
await Promise.all([search("zzz"), search("sunder")]);
return { html: searchHtml(ans), none: searchHtml({ leagues: [], teams: [] }), teams: found.teams.map((t) => t.key), asked };""")
        self.assertIn('data-team="t:sun"', got["html"])        # a team of a league never opened
        self.assertIn("EFL Championship, FA Cup", got["html"])
        self.assertIn("No team or league matches", got["none"])
        self.assertEqual(got["teams"], ["t:sun"])
        self.assertIn("/api/sports/search?q=zzz", got["asked"])

    def test_empty_index(self):
        self.assertIn("No games yet", self.run_js("return treeHtml([]);"))


if __name__ == "__main__":
    unittest.main()
