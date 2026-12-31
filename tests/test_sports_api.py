"""The Sports page's routes over HTTP, with the real server and index on a scratch data folder."""

import datetime
import http.client
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.parse
from unittest import mock

from app import config as configmod
from app import guide
from app import server as servermod
from app.sports import index
from app.sports.sources import ZONE

H = 3600
SOCCER = "Unamerican Football"
SECRET_URL = "http://host.example/live/someuser/somepass/777.ts"


def game(gid, league, league_id, start, away, home, kind="league", country="England"):
    return {"source": "espn", "id": gid, "sport": SOCCER, "country": country, "league": league,
            "league_id": league_id, "kind": kind, "start": start, "stop": None, "title": "%s at %s" % (away, home),
            "teams": [{"name": away, "id": away[:3], "logo": ""}, {"name": home, "id": home[:3], "logo": ""}],
            "broadcasts": []}


def _from_noon():
    """A running clock that starts at 12:00 UTC today, so the games hours ahead stay on one UTC and Eastern date."""
    real = time.time
    offset = datetime.datetime.now(datetime.timezone.utc).replace(hour=12, minute=0, second=0).timestamp() - real()
    return lambda: real() + offset


class SportsBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = os.path.join(tmp.name, "cache")
        os.mkdir(self.cache)
        for patch in (mock.patch.object(guide, "CACHE_DIR", self.cache),
                      mock.patch.object(configmod, "DATA_DIR", tmp.name),
                      mock.patch("time.time", _from_noon())):
            patch.start()
            self.addCleanup(patch.stop)
        self.now = int(time.time())
        self.store = configmod.ConfigStore(os.path.join(tmp.name, "config.json"))
        self.store.load()
        app = servermod.App(self.store, None, servermod.RingLogHandler(50))
        self.httpd = servermod.make_server(app, "127.0.0.1", 0)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        threading.Thread(target=self.httpd.serve_forever, args=(0.01,), daemon=True).start()

    def seed(self):
        today = index._days(self.now, ZONE)[0]
        # Between ~19:00-22:00 UTC the +5h cup game crosses UTC midnight while the +2h game (and the
        # UTC date the day view queries) does not, so the cup game falls off the queried day. In
        # that window only, start the cup game at the league game's start instead.
        utc = datetime.timezone.utc
        cup_start = self.now + 5 * H
        if (datetime.datetime.fromtimestamp(cup_start, utc).date()
                != datetime.datetime.fromtimestamp(self.now + 2 * H, utc).date()):
            cup_start = self.now + 2 * H
        games = [game("1", "English Premier League", "soccer/eng.1", self.now + 2 * H, "Arsenal", "Bournemouth"),
                 game("2", "English FA Cup", "soccer/eng.fa", cup_start, "Chelsea", "Arsenal", kind="cup")]

        def match(config, built):
            # The shape match.find hands the index: ids, a URL and evidence that must never reach the browser.
            return {g["key"]: [{"provider": "p1", "provider_name": "FastChannels", "provider_kind": "fastchannels",
                                "stream_id": "777", "url": SECRET_URL, "name": "Arsenal v. Bournemouth",
                                "evidence": "broadcaster Peacock"}]
                    for g in built if "Bournemouth" in g["title"]}

        index.refresh({}, now=self.now, sleep=lambda s: None, sources={
            "espn": lambda day: games if day == today else [], "match": match,
            "badge": lambda found: "fastchannels" if found else None})

    def request(self, path, **query):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        try:
            conn.request("GET", path + ("?" + urllib.parse.urlencode(query) if query else ""))
            response = conn.getresponse()
            return response.status, response.read().decode()
        finally:
            conn.close()

    def post(self, path, body):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=10)
        try:
            conn.request("POST", path, json.dumps(body), {"Content-Type": "application/json"})
            response = conn.getresponse()
            return response.status, json.loads(response.read().decode())
        finally:
            conn.close()

    def get(self, path, **query):
        status, body = self.request(path, **query)
        self.assertEqual(status, 200, body)
        return json.loads(body)


class SportsApiCase(SportsBase):
    def test_empty_index_is_building(self):
        data = self.get("/api/sports")
        self.assertEqual(data["sports"], [])
        self.assertEqual(data["status"]["state"], "building")
        self.assertEqual(set(data["status"]["sources"]), {"espn", "justwatch", "thesportsdb"})

    def test_tree_and_status(self):
        self.seed()
        data = self.get("/api/sports")
        self.assertEqual(data["status"]["state"], "ready")
        self.assertEqual(data["status"]["refreshed_at"], self.now)
        self.assertEqual(data["status"]["sources"]["thesportsdb"], "off")
        sport = data["sports"][0]
        self.assertEqual((sport["sport"], sport["games"]), (SOCCER, 2))
        names = [x["name"] for c in sport["countries"] for x in c["leagues"]]
        self.assertEqual(names, ["English FA Cup", "English Premier League"])

    def test_watch_is_what_the_game_channel_starts_on(self):
        self.seed()
        key = self.get("/api/sports")["sports"][0]["countries"][0]["leagues"][1]["key"]
        gid = self.get("/api/sports/league", key=key)["games"][0]["key"]
        with mock.patch("app.sports.channels.first_streams", return_value={gid: {"provider": "p5", "stream_id": "2.1"}}):
            league = self.get("/api/sports/league", key=key)["games"]
            day = self.get("/api/sports/day", date=datetime.datetime.fromtimestamp(self.now + 2 * H, datetime.timezone.utc).date().isoformat(), sport=SOCCER)["leagues"]
        shown = [g["watch"]["stream_id"] for g in league + [g for lg in day for g in lg["games"]] if g["key"] == gid]
        self.assertEqual(shown, ["2.1", "2.1"])

    def test_league_games_carry_only_safe_sources(self):
        self.seed()
        key = self.get("/api/sports")["sports"][0]["countries"][0]["leagues"][1]["key"]
        status, body = self.request("/api/sports/league", key=key)
        self.assertEqual(status, 200, body)
        for leak in ("somepass", "someuser", "http://", "evidence"):
            self.assertNotIn(leak, body)
        data = json.loads(body)
        self.assertEqual(data["league"]["name"], "English Premier League")
        self.assertEqual(sorted(t["name"] for t in data["teams"]), ["Arsenal", "Bournemouth"])
        g = data["games"][0]
        self.assertEqual(set(g), {"key", "start", "stop", "title", "timed", "final", "league", "teams", "badge", "on", "sources", "guide", "watch", "record"})
        # the Guide page's row of the stream and its feed, for the watch page
        self.assertEqual(g["watch"], {"row": "s:p1/777", "provider": "p1", "stream_id": "777"})
        self.assertEqual(g["badge"], "fastchannels")
        self.assertEqual(g["sources"], [{"provider": "FastChannels", "provider_id": "p1",
                                         "provider_kind": "fastchannels",
                                         "name": "Arsenal v. Bournemouth", "group": "", "why": "broadcaster Peacock"}])

    def test_team_has_every_competition(self):
        self.seed()
        league = self.get("/api/sports")["sports"][0]["countries"][0]["leagues"][1]["key"]
        team = next(t for t in self.get("/api/sports/league", key=league)["teams"] if t["name"] == "Arsenal")
        data = self.get("/api/sports/team", key=team["key"])
        self.assertEqual(data["team"]["name"], "Arsenal")
        self.assertEqual([g["league"]["name"] for g in data["games"]], ["English Premier League", "English FA Cup"])
        self.assertIsNone(data["games"][1]["badge"])
        self.assertEqual(data["games"][1]["sources"], [])
        self.assertIsNone(data["games"][1]["watch"])

    def test_whole_card_estimate_keeps_the_schedule_stop_unknown(self):
        card = {"key": "g", "sport": "Combat", "league": {"name": "Boxing"}, "title": "Devin Haney vs Liam Paro",
                "teams": [], "sources": [], "start": self.now, "stop": None}
        self.assertEqual(servermod.sports_game(card)["estimated_end"], self.now + 7 * H)
        self.assertEqual(servermod.sports_game(dict(card, title="UFC 334: Main Card"))["estimated_end"], self.now + 4 * H)
        card["main_start"] = self.now + 2 * H
        shown = servermod.sports_game(card)
        self.assertIsNone(shown["stop"])
        self.assertEqual(shown["estimated_end"], self.now + 6 * H)
        for change in ({"stop": self.now + H}, {"title": "UFC 334 Prelims"}, {"final": True}, {"timed": False}):
            self.assertNotIn("estimated_end", servermod.sports_game(dict(card, **change)), change)

    def test_watch_is_the_best_source_that_is_not_4k(self):
        def src(sid, name):
            return {"provider": "p1", "provider_name": "One", "provider_kind": "iptv", "stream_id": sid, "name": name}
        base = {"key": "g", "start": 0, "stop": None, "title": "", "league": {}, "teams": [], "badge": "iptv"}
        pick = lambda *s: servermod.sports_game({**base, "sources": list(s)})["watch"]["stream_id"]
        self.assertEqual(pick(src("1", "US: FOX 4K"), src("2", "US: FOX HD")), "2")
        old = servermod.sports_game({**base, "sources": [src("1", "US: FOX UHD"), src("2", "Sky Ultra HD 1")]})
        self.assertIsNone(old["watch"])
        lead = servermod.sports_game({**base, "sources": [src("1", "FOX"), src("2", "FOX 5")]},
                                     first={"provider": src("2", "")["provider"], "stream_id": "2"})
        self.assertEqual((lead["watch"]["stream_id"], [s["name"] for s in lead["sources"]]), ("2", ["FOX 5", "FOX"]))
        first = servermod.sports_game({**base, "sources": [src("1", "FOX")]}, first={"provider": "p5", "stream_id": "107/2.1"})
        self.assertEqual(first["watch"], {"row": "s:p5/107/2.1", "provider": "p5", "stream_id": "107/2.1"})
        self.assertIsNone(old["badge"])
        self.assertEqual(old["sources"], [])
        self.assertEqual(pick(src("3", "Peacock 01"), src("4", "FOX")), "3")

    def test_on_lists_the_us_networks(self):
        # The row's networks: US broadcasts (a nameless country counts as US), de-duplicated;
        # every country's when none is US.
        base = {"key": "g", "start": 0, "stop": None, "title": "", "league": {}, "teams": [], "badge": None, "sources": []}
        on = lambda casts: servermod.sports_game({**base, "broadcasts": casts})["on"]
        self.assertEqual(on([{"name": "FOX", "country": "US"}, {"name": "TSN", "country": "Canada"},
                             {"name": "ESPN", "country": ""}, {"name": "FOX", "country": "United States"}]),
                         ["FOX", "ESPN"])
        self.assertEqual(on([{"name": "TSN", "country": "Canada"}, {"name": "DAZN", "country": "Canada"}]),
                         ["TSN", "DAZN"])                                       # no US cast: all of them
        self.assertEqual(on([]), [])
        self.assertEqual(on(None), [])

    def test_search_ignores_case_and_accents(self):
        self.seed()
        data = self.get("/api/sports/search", q="ARSÉNAL")
        self.assertEqual(data["leagues"], [])
        self.assertEqual([(t["name"], t["sport"], t["league_names"]) for t in data["teams"]],
                         [("Arsenal", SOCCER, ["English FA Cup", "English Premier League"])])
        found = self.get("/api/sports/search", q="english")["leagues"]
        self.assertEqual([(x["name"], x["games"]) for x in found], [("English FA Cup", 1), ("English Premier League", 1)])
        self.assertEqual(self.get("/api/sports/search", q=" "), {"leagues": [], "teams": []})
        self.assertEqual(len(index.search("a", limit=1)["teams"]), 1)

    def test_unknown_key_is_404(self):
        self.seed()
        for path in ("/api/sports/league", "/api/sports/team"):
            status, body = self.request(path, key="nope")
            self.assertEqual(status, 404, body)
            self.assertIn("error", json.loads(body))
        self.assertEqual(self.request("/api/sports/league")[0], 404)


def lazy_taxonomy():
    from app.sports import taxonomy
    return taxonomy


class SportsGuideApiTest(SportsBase):
    EPL = "unamerican-football/england/english-premier-league"
    ARSENAL = "unamerican-football/england/arsenal"

    def setUp(self):
        super().setUp()
        self.store.update(lambda cfg: cfg.update(timezone="UTC"))
        self.seed()
        self.date = datetime.datetime.fromtimestamp(self.now + 2 * H, datetime.timezone.utc).date().isoformat()

    def test_pinned_schedule(self):
        self.store.update(lambda cfg: cfg["sports"].update(pinned=[SOCCER, "Basketball"]))
        today = index._days(self.now, ZONE)[0]
        games = [dict(game(str(i), name, str(i), self.now + H, "Away", "Home"), sport=name)
                 for i, name in enumerate([SOCCER, "Basketball", "Cricket"])]
        index.refresh({}, now=self.now + 7200, sleep=lambda s: None, sources={
            "espn": lambda day: games if day == today else []})
        data = self.get("/api/sports/day", date=self.date, sport="pinned")
        self.assertEqual(data["sport"], "pinned")
        self.assertCountEqual([l["sport"] for l in data["leagues"]], [SOCCER, "Basketball"])
        self.assertEqual(data["days"][0]["games"], 2)
        self.store.update(lambda cfg: cfg["sports"].update(pinned=[]))
        self.assertIn(self.get("/api/sports/day", sport="pinned")["sport"], [g["sport"] for g in games])

    def test_day_view(self):
        data = self.get("/api/sports/day", date=self.date)
        self.assertEqual((data["date"], data["sport"]), (self.date, SOCCER))
        self.assertEqual(len(data["days"]), 14)
        self.assertEqual(data["counter"], {"used": 0, "limit": 100})
        self.assertEqual(data["status"], {"state": "ready", "refreshed_at": self.now, "sources": {
            "espn": "ok", "justwatch": "ok", "thesportsdb": "off"}})
        self.assertEqual(data["sports"], [{"sport": SOCCER, "pinned": False, "games": sum(
            len(lg["games"]) for lg in data["leagues"])}])
        self.assertTrue(all(g["guide"] is None for lg in data["leagues"] for g in lg["games"]))
        self.assertEqual(set(data["leagues"][0]), {"key", "name", "country", "kind", "logo", "in_guide", "pinned", "games"})

        status, out = self.post("/api/sports/guide", {"kind": "league", "key": self.EPL, "on": True})
        self.assertEqual(status, 200, out)
        self.assertEqual(out, {"guide": [{"kind": "league", "key": self.EPL}], "counter": {"used": 1, "limit": 100}})
        data = self.get("/api/sports/day", date=self.date)
        first = data["leagues"][0]
        self.assertEqual((first["key"], first["in_guide"]), (self.EPL, True))
        self.assertEqual(first["games"][0]["guide"], {"state": "in_guide", "channel": 6000,
                                                      "from": first["games"][0]["start"] - 24 * H, "by": "league"})
        self.assertTrue(first["games"][0]["league"]["in_guide"])          # the game panel's switches
        self.assertEqual([t["in_guide"] for t in first["games"][0]["teams"]], [False, False])
        self.assertEqual(self.request("/api/sports/day", date="12/11")[0], 400)
        self.assertEqual(self.request("/api/sports/day", sport="Soccer")[0], 400)

    def test_team_follow_covers_the_cup_and_search_and_team_say_so(self):
        status, out = self.post("/api/sports/guide", {"kind": "team", "key": self.ARSENAL, "on": True})
        self.assertEqual(status, 200, out)
        team = self.get("/api/sports/team", key=self.ARSENAL)
        self.assertTrue(team["in_guide"])
        self.assertEqual([(g["guide"]["state"], g["guide"]["channel"], g["guide"]["by"]) for g in team["games"]],
                         [("in_guide", 6250, "team"), ("no_source", 6000, "team")])
        self.assertEqual([{t["name"]: t["in_guide"] for t in g["teams"]} for g in team["games"]],
                         [{"Arsenal": True, "Bournemouth": False}, {"Chelsea": False, "Arsenal": True}])
        self.assertFalse(team["games"][0]["league"]["in_guide"])
        found = self.get("/api/sports/search", q="arsenal")["teams"][0]
        self.assertEqual((found["in_guide"], found["games"]), (True, 2))
        self.assertFalse(self.get("/api/sports/search", q="english")["leagues"][0]["in_guide"])
        browse = self.get("/api/sports/browse", sport=SOCCER)
        self.assertEqual(browse["sport"], SOCCER)
        teams = {t["name"]: t for c in browse["countries"] for lg in c["leagues"] for t in lg["teams"]}
        self.assertEqual((teams["Arsenal"]["in_guide"], teams["Arsenal"]["games"]), (True, 2))
        self.assertFalse(teams["Chelsea"]["in_guide"])
        status, out = self.post("/api/sports/guide", {"kind": "team", "key": self.ARSENAL, "on": False})
        self.assertEqual(out["guide"], [])
        # an unknown key is refused when added, never when taken out
        self.assertEqual(self.post("/api/sports/guide", {"kind": "team", "key": "nope", "on": True})[0], 400)
        self.assertEqual(self.post("/api/sports/guide", {"kind": "team", "key": "nope", "on": False})[0], 200)
        self.assertEqual(self.post("/api/sports/guide", {"kind": "sport", "key": SOCCER, "on": True})[0], 400)

    def test_taking_out_a_league_also_drops_its_entry_under_a_key_that_merged_into_it(self):
        old = "unamerican-football/intl/premier-league"
        self.store.update(lambda cfg: cfg["sports"].update(guide=[{"kind": "league", "key": old}]))
        merged = lambda kind, keys: {k: self.EPL for k in keys if k == old}
        with mock.patch("app.sports.index.canonical", side_effect=merged):
            status, out = self.post("/api/sports/guide", {"kind": "league", "key": self.EPL, "on": False})
        self.assertEqual((status, out["guide"]), (200, []))

    def test_taking_out_a_team_also_drops_its_entry_under_a_key_that_merged_into_it(self):
        old = "unamerican-football/intl/arsenal"
        self.store.update(lambda cfg: cfg["sports"].update(guide=[{"kind": "team", "key": old}]))
        merged = lambda kind, keys: {k: self.ARSENAL for k in keys if kind == "team" and k == old}
        with mock.patch("app.sports.index.canonical", side_effect=merged):
            status, out = self.post("/api/sports/guide", {"kind": "team", "key": self.ARSENAL, "on": False})
        self.assertEqual((status, out["guide"]), (200, []))

    def test_a_follow_plans_the_game_channels(self):
        from app.sports import channels
        chelsea = "unamerican-football/england/chelsea"
        # Chelsea's cup game (+5 h) is numbered first; the league's earlier game (+2 h) comes in later
        self.assertEqual(self.post("/api/sports/guide", {"kind": "team", "key": chelsea, "on": True})[0], 200)
        self.assertEqual([(c["uuid"], c["name"]) for c in channels.channels()], [("game-6000", "Arsenal v Chelsea")])
        self.assertEqual(self.post("/api/sports/guide", {"kind": "league", "key": self.EPL, "on": True})[0], 200)
        self.assertEqual([(c["uuid"], c["name"], c["streams"]) for c in channels.channels()],
                         [("game-6000", "Arsenal v Chelsea", []),
                          ("game-6250", "Bournemouth v Arsenal", [{"provider": "p1", "stream_id": "777", "sure": True}])])
        with open(channels.path(), encoding="utf-8") as f:
            self.assertNotIn(SECRET_URL, f.read())
        # the page reads the stored numbers: the same as the playlist
        day = self.get("/api/sports/day", date=self.date)
        self.assertEqual({g["title"]: g["guide"]["channel"] for lg in day["leagues"] for g in lg["games"]},
                         {"Arsenal at Bournemouth": 6250, "Chelsea at Arsenal": 6000})
        self.assertEqual(self.post("/api/sports/guide", {"kind": "team", "key": chelsea, "on": False})[0], 200)
        self.assertEqual([c["uuid"] for c in channels.channels()], ["game-6250"])

    def test_counter_counts_a_game_channel_the_index_no_longer_lists(self):
        self.assertEqual(self.post("/api/sports/guide", {"kind": "league", "key": self.EPL, "on": True})[0], 200)
        with mock.patch.object(index, "followed", return_value=[]):     # dropped three hours after its start
            self.assertEqual(self.get("/api/sports/day", date=self.date)["counter"], {"used": 1, "limit": 100})

    def test_off_season_leagues_only_with_the_toggle(self):
        wnba = {"sport": "basketball", "slug": "wnba", "id": "59", "name": "WNBA", "country": "United States",
                "kind": "league"}
        from app.sports import sources
        self.assertIs(index._default_sources()["espn_leagues"], sources.espn_leagues)
        index.refresh({}, now=self.now, sleep=lambda s: None,
                      sources={"espn": lambda day: [], "espn_leagues": lambda: [wnba]})
        key = "basketball/united-states/wnba"
        self.assertEqual(self.get("/api/sports/search", q="wnba")["leagues"], [])
        found = self.get("/api/sports/search", q="wnba", offseason="1")["leagues"]
        self.assertEqual([(x["key"], x["games"]) for x in found], [(key, 0)])
        self.assertEqual(self.get("/api/sports/browse", sport="Basketball")["countries"], [])
        shown = self.get("/api/sports/browse", sport="Basketball", offseason="1")["countries"]
        self.assertEqual([(c["country"], [lg["key"] for lg in c["leagues"]]) for c in shown], [("United States", [key])])
        self.assertEqual(self.get("/api/sports/league", key=key)["games"], [])      # a deep link always answers
        status, out = self.post("/api/sports/guide", {"kind": "league", "key": key, "on": True})
        self.assertEqual(status, 200, out)          # followed now, it waits for its games

    def test_pin_a_league_and_a_club(self):
        status, out = self.post("/api/sports/pin", {"kind": "team", "key": self.ARSENAL, "pinned": True})
        self.assertEqual((status, out), (200, {"favorites": [{"kind": "team", "key": self.ARSENAL}]}))
        self.post("/api/sports/pin", {"kind": "league", "key": self.EPL, "pinned": True})
        self.post("/api/sports/pin", {"sport": "Hockey", "pinned": True})       # sport pins are kept beside them
        self.assertEqual(self.store.get()["sports"]["pinned"], ["Hockey"])
        data = self.get("/api/sports/day", date=self.date)
        self.assertEqual([(lg["key"], lg["pinned"]) for lg in data["leagues"]][0], (self.EPL, True))
        self.assertEqual([(c["key"], len(c["games"])) for c in data["clubs"]], [(self.ARSENAL, 2)])   # league and cup
        browse = self.get("/api/sports/browse", sport=SOCCER)["countries"][0]["leagues"]
        self.assertEqual({lg["key"]: lg["pinned"] for lg in browse}[self.EPL], True)
        self.assertTrue(all(t["pinned"] == (t["key"] == self.ARSENAL) for lg in browse for t in lg["teams"]))
        self.assertTrue(self.get("/api/sports/league", key=self.EPL)["pinned"])
        self.assertTrue(self.get("/api/sports/team", key=self.ARSENAL)["pinned"])
        self.assertEqual({t["key"]: t["pinned"] for t in self.get("/api/sports/league", key=self.EPL)["teams"]}[self.ARSENAL], True)
        self.assertTrue(self.get("/api/sports/search", q="arsenal")["teams"][0]["pinned"])
        self.assertEqual(self.post("/api/sports/pin", {"kind": "team", "key": "nope/x", "pinned": True})[0], 400)
        self.assertEqual(self.post("/api/sports/pin", {"kind": "sport", "key": SOCCER, "pinned": True})[0], 400)
        # a key that became another's is unpinned with it
        self.store.update(lambda cfg: cfg["sports"]["favorites"].append({"kind": "team", "key": "old/arsenal"}))
        with mock.patch.object(index, "canonical", return_value={"old/arsenal": self.ARSENAL}):
            out = self.post("/api/sports/pin", {"kind": "team", "key": self.ARSENAL, "pinned": False})[1]
        self.assertEqual(out, {"favorites": [{"kind": "league", "key": self.EPL}]})

    def test_filter(self):
        def save(dim, mode, items):
            status, out = self.post("/api/sports/filter", {"dimension": dim, "mode": mode})
            self.assertEqual(status, 200, out)
            for i in items:     # one item at a time, onto what the server has
                status, out = self.post("/api/sports/filter", {"dimension": dim, "item": i, "on": True})
                self.assertEqual(status, 200, out)
            return out["filter"]

        got = self.get("/api/sports/filter")
        self.assertEqual(got["filter"]["regions"], {"mode": "all", "items": []})
        self.assertIn({"country": "England", "region": "Europe"}, got["countries"])
        self.assertIn("Middle East", got["regions"])
        self.assertEqual(self.post("/api/sports/filter", {"dimension": "kinds", "mode": "all"})[0], 400)
        self.assertEqual(self.post("/api/sports/filter", {"dimension": "regions", "mode": "maybe"})[0], 400)
        self.assertEqual(self.post("/api/sports/filter", {"dimension": "regions"})[0], 400)
        self.assertEqual(self.post("/api/sports/filter", {"dimension": "regions", "item": "Asia", "on": 1})[0], 400)

        # Never show Europe: nothing of England on the day, in Browse, in the counts or in search
        self.assertEqual(save("regions", "never", ["Europe"])["regions"], {"mode": "never", "items": ["Europe"]})
        day = self.get("/api/sports/day", date=self.date)
        self.assertEqual((day["leagues"], day["sports"], day["filters"]), ([], [], 1))
        self.assertEqual(self.get("/api/sports/browse", sport=SOCCER)["countries"], [])
        self.assertEqual(self.get("/api/sports/search", q="arsenal")["teams"], [])
        self.assertEqual(len(self.get("/api/sports/search", q="arsenal", all="1")["teams"]), 1)   # the pickers find it
        save("regions", "all", [])        # the mode decides: show all again, the items kept for later
        self.assertEqual(self.get("/api/sports/filter")["filter"]["regions"], {"mode": "all", "items": ["Europe"]})

        # Only show Arsenal: just its games, in any league; the guide is never filtered
        save("teams", "only", [self.ARSENAL])
        self.assertEqual(self.get("/api/sports/filter")["names"][self.ARSENAL]["name"], "Arsenal")
        self.store.update(lambda cfg: cfg["sports"]["filter"]["teams"]["items"].append("old/arsenal"))
        with mock.patch.object(index, "canonical", side_effect=lambda kind, keys: {
                "old/arsenal": self.ARSENAL} if kind == "team" and "old/arsenal" in keys else {}):
            self.assertEqual(self.get("/api/sports/filter")["names"]["old/arsenal"]["name"], "Arsenal")
        self.post("/api/sports/filter", {"dimension": "teams", "item": "old/arsenal", "on": False})
        day = self.get("/api/sports/day", date=self.date)
        self.assertEqual(sorted(lg["name"] for lg in day["leagues"]), ["English FA Cup", "English Premier League"])
        browse = self.get("/api/sports/browse", sport=SOCCER)["countries"][0]["leagues"]
        self.assertTrue(all([t["key"] for t in lg["teams"]] == [self.ARSENAL] for lg in browse))
        save("teams", "never", [self.ARSENAL])
        self.assertEqual(self.get("/api/sports/day", date=self.date)["leagues"], [])   # both games have Arsenal
        self.post("/api/sports/guide", {"kind": "league", "key": self.EPL, "on": True})
        self.assertEqual(self.get("/api/sports/day", date=self.date)["counter"]["used"], 1)
        self.post("/api/sports/filter", {"dimension": "teams", "item": self.ARSENAL, "on": False})
        save("teams", "all", [])

        save("sports", "never", [SOCCER])
        self.assertEqual(self.get("/api/sports/day", date=self.date)["sports"], [])
        self.post("/api/sports/filter", {"dimension": "sports", "item": SOCCER, "on": False})
        save("sports", "only", ["Hockey"])
        self.assertEqual([x["sport"] for x in self.get("/api/sports/day", date=self.date, offseason="1")["sports"]],
                         ["Hockey"])
        self.post("/api/sports/filter", {"dimension": "sports", "item": "Hockey", "on": False})
        save("sports", "all", [])
        save("leagues", "never", [self.EPL])
        self.assertEqual([lg["key"] for lg in self.get("/api/sports/day", date=self.date)["leagues"]],
                         ["unamerican-football/england/english-fa-cup"])
        save("countries", "only", ["Spain"])
        self.assertEqual(self.get("/api/sports/day", date=self.date)["leagues"], [])

    def test_a_club_of_a_hidden_country_stays_hidden_in_an_international_cup(self):
        today = index._days(self.now + H, ZONE)[0]     # the refresh below runs an hour on: its first Eastern day
        games = [game("1", "English Premier League", "soccer/eng.1", self.now + 2 * H, "Arsenal", "Bournemouth"),
                 game("9", "UEFA Champions League", "soccer/uefa.champions", self.now + 3 * H, "Real Madrid", "Arsenal",
                      kind="international", country="")]
        # an hour on, so today is read again
        index.refresh({}, now=self.now + H, sleep=lambda s: None, sources={"espn": lambda day: games if day == today else []})
        self.post("/api/sports/pin", {"kind": "team", "key": self.ARSENAL, "pinned": True})
        self.post("/api/sports/filter", {"dimension": "regions", "mode": "never"})
        self.post("/api/sports/filter", {"dimension": "regions", "item": "Europe", "on": True})
        day = self.get("/api/sports/day", date=self.date)
        self.assertEqual([lg["name"] for lg in day["leagues"]], ["UEFA Champions League"])   # listed as International
        self.assertEqual(day["clubs"], [])
        browse = self.get("/api/sports/browse", sport=SOCCER)["countries"]
        self.assertEqual([c["country"] for c in browse], ["International"])
        self.assertNotIn(self.ARSENAL, [t["key"] for lg in browse[0]["leagues"] for t in lg["teams"]])

    def test_pin(self):
        status, out = self.post("/api/sports/pin", {"sport": "Hockey", "pinned": True})
        self.assertEqual((status, out), (200, {"pinned": ["Hockey"]}))
        data = self.get("/api/sports/day", date=self.date)
        # a pinned sport with no games in the 14 days is hidden, and the page opens on one that has games
        self.assertEqual((data["sport"], [s["sport"] for s in data["sports"]]), (SOCCER, [SOCCER]))
        data = self.get("/api/sports/day", date=self.date, offseason="1")      # unless Off-season is on
        self.assertEqual(data["sports"][0], {"sport": "Hockey", "pinned": True, "games": 0})
        self.assertEqual(len(data["sports"]), len(lazy_taxonomy().SPORTS))
        self.assertEqual(self.get("/api/sports/day", date=self.date, sport="Hockey")["sport"], "Hockey")
        self.assertEqual(self.post("/api/sports/pin", {"sport": "Hockey", "pinned": False})[1], {"pinned": []})
        self.assertEqual(self.post("/api/sports/pin", {"sport": "Soccer", "pinned": True})[0], 400)

    def test_game_limit_saved_from_page(self):
        status, out = self.post("/api/sports/limit", {"limit": 3})
        self.assertEqual(status, 200, out)
        self.assertEqual((out["limit"], out["counter"]["limit"]), (3, 3))
        self.assertEqual(self.store.get()["sports"]["game_limit"], 3)
        self.assertEqual(self.get("/api/sports/day", date=self.date)["counter"]["limit"], 3)
        for bad in (0, 301, "5", True, None):
            self.assertEqual(self.post("/api/sports/limit", {"limit": bad})[0], 400, bad)

    def test_over_the_cap_is_409(self):
        start = self.now + 30 * H
        many = [game(str(100 + i), "English Championship", "soccer/eng.2", start + i * 60, "Home%d" % i, "Away%d" % i)
                for i in range(101)]
        today = index._days(self.now, ZONE)
        index.refresh({}, now=self.now + 2 * H, sleep=lambda s: None, sources={
            "espn": lambda day: many if day in today[1:3] else []})
        key = "unamerican-football/england/english-championship"
        status, out = self.post("/api/sports/guide", {"kind": "league", "key": key, "on": True})
        self.assertEqual(status, 409, out)
        self.assertEqual(out["count"], 101)
        day = datetime.datetime.fromtimestamp(start, datetime.timezone.utc).date()
        first = int(datetime.datetime.combine(day, datetime.time.min, tzinfo=datetime.timezone.utc).timestamp())
        self.assertEqual(out["window"], {"start": first, "stop": first + 24 * H})     # the local day
        self.assertIn("would have 101 game channels. coax allows 100 a day: Channels DVR lists only",
                      out["error"])
        self.assertEqual(self.store.get()["sports"]["guide"], [])


class SportsMergedLeagueApiTest(SportsBase):
    """A league followed under one source's key, which a later refresh merges into another source's league."""
    OLD = "unamerican-football/intl/premier-league"
    EPL = "unamerican-football/england/english-premier-league"

    def test_a_follow_under_a_key_that_merged_away_still_counts(self):
        self.store.update(lambda cfg: cfg.update(timezone="UTC"))
        today = index._days(self.now, ZONE)[0]
        espn = game("1", "English Premier League", "soccer/eng.1", self.now + 2 * H, "Arsenal", "Bournemouth")
        jw = dict(espn, source="justwatch", id="se-1", league="Premier League", league_id="scn-1", country="")
        fns = {"justwatch": lambda c, day: [jw] if day == today else [], "justwatch_countries": lambda: ["US"]}
        index.refresh({}, now=self.now, sleep=lambda s: None, sources=fns)
        status, out = self.post("/api/sports/guide", {"kind": "league", "key": self.OLD, "on": True})
        self.assertEqual((status, out["counter"]), (200, {"used": 1, "limit": 100}))
        # ESPN lists the same game: one league row now, under ESPN's key
        index.refresh({}, now=self.now, sleep=lambda s: None,
                      sources=dict(fns, espn=lambda day: [espn] if day == today else []))
        self.assertIsNone(index.league(self.OLD))
        self.assertEqual(self.store.get()["sports"]["guide"], [{"kind": "league", "key": self.OLD}])   # not rewritten
        date = datetime.datetime.fromtimestamp(self.now + 2 * H, datetime.timezone.utc).date().isoformat()
        day = self.get("/api/sports/day", date=date)
        [row] = day["leagues"]
        self.assertEqual((row["key"], row["in_guide"]), (self.EPL, True))
        self.assertEqual((row["games"][0]["guide"]["state"], row["games"][0]["guide"]["by"]), ("no_source", "league"))
        self.assertTrue(row["games"][0]["league"]["in_guide"])
        self.assertEqual(day["counter"], {"used": 1, "limit": 100})
        self.assertTrue(self.get("/api/sports/league", key=self.EPL)["in_guide"])
        self.assertTrue(self.get("/api/sports/search", q="premier")["leagues"][0]["in_guide"])
        browse = self.get("/api/sports/browse", sport=SOCCER)
        self.assertEqual([lg["in_guide"] for c in browse["countries"] for lg in c["leagues"]], [True])
        from app.sports import channels
        # the game is ESPN's now ("espn:1"): the same game channel and hub channel id, never a second one
        before = channels.channels()
        self.assertEqual([(c["name"], c["number"], c["game"]["key"]) for c in before],
                         [("Bournemouth v Arsenal", "6000", "justwatch:se-1")])
        channels.plan(self.store.get(), self.now)
        self.assertEqual([(c["name"], c["number"], c["id"], c["game"]["key"]) for c in channels.channels()],
                         [("Bournemouth v Arsenal", "6000", before[0]["id"], "espn:1")])


class SportsSessionsApiTest(SportsBase):
    F1 = "motorsport/intl/formula-1"
    ALL = ["practice", "sprint", "qualifying", "race"]

    def setUp(self):
        super().setUp()
        self.store.update(lambda cfg: cfg.update(timezone="UTC"))
        self.date = datetime.datetime.fromtimestamp(self.now + 2 * H, datetime.timezone.utc).date().isoformat()

    def seed_f1(self, titles):
        today = index._days(self.now, ZONE)[0]
        games = [{"source": "espn", "id": str(i), "sport": "Motorsport", "country": "", "league": "Formula 1",
                  "league_id": "racing/f1", "kind": "league", "start": self.now + 2 * H, "stop": None, "title": t,
                  "teams": [], "broadcasts": []} for i, t in enumerate(titles)]
        games.append(game("900", "English Premier League", "soccer/eng.1", self.now + 2 * H, "Arsenal", "Bournemouth"))
        index.refresh({}, now=self.now, sleep=lambda s: None, sources={
            "espn": lambda day: games if day == today else []})

    def follow(self, **more):
        return self.post("/api/sports/guide", dict({"kind": "league", "key": self.F1, "on": True}, **more))

    def league(self):
        return self.get("/api/sports/day", date=self.date, sport="Motorsport")["leagues"][0]

    def browse(self):
        return self.get("/api/sports/browse", sport="Motorsport")["countries"][0]["leagues"][0]

    def test_sessions_on_the_rows_and_a_change_on_a_league_in_the_guide(self):
        self.seed_f1(["Miami Grand Prix Practice 1", "Miami Grand Prix Qualifying", "Miami Grand Prix"])
        row = self.league()
        self.assertEqual((row["key"], row["in_guide"], row["sessions"]), (self.F1, False, None))
        self.assertEqual({g["title"]: g["session"] for g in row["games"]}, {
            "Miami Grand Prix Practice 1": "practice", "Miami Grand Prix Qualifying": "qualifying",
            "Miami Grand Prix": "race"})
        self.assertIsNone(row["games"][0]["league"]["sessions"])
        self.assertIsNone(self.browse()["sessions"])

        self.assertEqual(self.follow()[1], {"guide": [{"kind": "league", "key": self.F1}],
                                            "counter": {"used": 3, "limit": 100}})
        self.assertEqual((self.league()["sessions"], self.browse()["sessions"]), (self.ALL, self.ALL))

        status, out = self.follow(sessions=["race", "qualifying", "parade"])
        self.assertEqual((status, out), (200, {"guide": [{"kind": "league", "key": self.F1,
                                                          "sessions": ["qualifying", "race"]}],
                                               "counter": {"used": 2, "limit": 100}}))
        row = self.league()
        self.assertEqual((row["sessions"], self.browse()["sessions"]), (["qualifying", "race"], ["qualifying", "race"]))
        # the league alone answers them too: the page reads its session boxes from there
        self.assertEqual(self.get("/api/sports/league", key=self.F1)["sessions"], ["qualifying", "race"])
        self.assertEqual(row["games"][0]["league"]["sessions"], ["qualifying", "race"])      # the game panel's switch
        self.assertEqual({g["session"]: (g["guide"] or {}).get("channel") for g in row["games"]},
                         {"practice": None, "qualifying": 6001, "race": 6002})     # practice gave 6000 back
        from app.sports import channels
        self.assertEqual([c["number"] for c in channels.channels()], ["6001", "6002"])
        # on again without sessions keeps them; a list that is not one is refused; all four stores nothing
        self.assertEqual(self.follow()[1]["guide"][0]["sessions"], ["qualifying", "race"])
        self.assertEqual(self.follow(sessions="race")[0], 400)
        self.assertEqual(self.follow(sessions=self.ALL)[1]["guide"], [{"kind": "league", "key": self.F1}])

    def test_other_sports_carry_no_sessions(self):
        self.seed_f1(["Miami Grand Prix"])
        epl = "unamerican-football/england/english-premier-league"
        status, out = self.post("/api/sports/guide", {"kind": "league", "key": epl, "on": True, "sessions": ["race"]})
        self.assertEqual((status, out["guide"]), (200, [{"kind": "league", "key": epl}]))
        row = self.get("/api/sports/day", date=self.date, sport=SOCCER)["leagues"][0]
        self.assertNotIn("sessions", row)
        self.assertNotIn("session", row["games"][0])
        self.assertNotIn("sessions", row["games"][0]["league"])
        self.assertNotIn("sessions", self.get("/api/sports/browse", sport=SOCCER)["countries"][0]["leagues"][0])

    def test_the_cap_is_checked_on_the_sessions_picked(self):
        self.seed_f1(["Practice %d" % i for i in range(60)] + ["Race %d" % i for i in range(60)])
        self.assertEqual(self.follow()[0], 409)
        self.assertEqual(self.follow(sessions=["race"])[0], 200)
        status, out = self.follow(sessions=["practice", "race"])
        self.assertEqual((status, out["count"]), (409, 120))
        self.assertEqual(self.store.get()["sports"]["guide"], [{"kind": "league", "key": self.F1, "sessions": ["race"]}])


class SportsRecordApiTest(SportsGuideApiTest):
    def setUp(self):
        super().setUp()
        # a lineup Channels DVR has that sends its own guide: the one a recording can be made in
        self.store.update(lambda cfg: cfg["lineups"].append(
            {"id": "tv", "name": "TV", "guide": "xmltv", "channels": [], "dvr": {"key": "coaxtv"}}))

    def test_a_request_that_cannot_be_kept_leaves_no_guide_entry(self):
        from app.sports import record
        key = self.games()["Arsenal at Bournemouth"]["key"]
        with mock.patch.object(record, "hold", side_effect=OSError("read-only file system")):
            self.assertEqual(self.post("/api/sports/record", {"key": key, "on": True})[0], 500)
        self.assertEqual(self.store.get()["sports"]["guide"], [])

    def test_the_counter_says_when_no_lineup_lists_game_channels(self):
        self.assertNotIn("unlisted", self.get("/api/sports/day", date=self.date)["counter"])
        self.store.update(lambda cfg: [l.update(guide="gracenote") for l in cfg["lineups"]])
        self.assertIs(self.get("/api/sports/day", date=self.date)["counter"]["unlisted"], True)

    def test_record_is_refused_when_no_lineup_in_channels_dvr_lists_game_channels(self):
        key = self.games()["Arsenal at Bournemouth"]["key"]
        for change in ({"guide": "gracenote"}, {"dvr": {}}):
            self.store.update(lambda cfg, change=change: cfg["lineups"][-1].update(
                {"guide": "xmltv", "dvr": {"key": "coaxtv"}}, **change))
            status, out = self.post("/api/sports/record", {"key": key, "on": True})
            self.assertEqual(status, 409, change)
            self.assertIn("nothing would be recorded", out["error"])
        self.assertEqual(self.store.get()["sports"]["guide"], [])
        self.assertIsNone(self.games()["Arsenal at Bournemouth"]["record"])

    def games(self):
        return {g["title"]: g for lg in self.get("/api/sports/day", date=self.date)["leagues"] for g in lg["games"]}

    def test_record_puts_the_game_in_the_guide_and_cancel_takes_it_out(self):
        from app.sports import channels, record
        key = self.games()["Arsenal at Bournemouth"]["key"]
        self.assertIsNone(self.games()["Arsenal at Bournemouth"]["record"])
        status, out = self.post("/api/sports/record", {"key": key, "on": True})
        self.assertEqual((status, out), (200, {"record": {"state": "held", "error": ""},
                                               "counter": {"used": 1, "limit": 100}}))
        self.assertEqual(self.store.get()["sports"]["guide"], [{"kind": "game", "key": key}])
        self.assertEqual([c["name"] for c in channels.channels()], ["Bournemouth v Arsenal"])
        row = self.games()["Arsenal at Bournemouth"]
        self.assertEqual((row["record"], row["guide"]["by"]), ({"state": "held", "error": ""}, "game"))
        self.assertIsNone(self.games()["Chelsea at Arsenal"]["record"])
        with open(record.path(), encoding="utf-8") as f:     # held in the data folder, never in config
            self.assertEqual(set(json.load(f)), {key})
        # a second press keeps the one request and the one guide entry
        self.assertEqual(self.post("/api/sports/record", {"key": key, "on": True})[0], 200)
        self.assertEqual(len(self.store.get()["sports"]["guide"]), 1)

        status, out = self.post("/api/sports/record", {"key": key, "on": False})
        self.assertEqual((status, out["record"]), (200, None))
        self.assertEqual(self.store.get()["sports"]["guide"], [])
        self.assertEqual(channels.channels(), [])
        self.assertIsNone(self.games()["Arsenal at Bournemouth"]["record"])

    def test_a_game_its_league_follows_still_gets_its_own_entry_so_the_follow_can_go(self):
        from app.sports import channels
        self.post("/api/sports/guide", {"kind": "league", "key": self.EPL, "on": True})
        key = self.games()["Arsenal at Bournemouth"]["key"]
        self.assertEqual(self.post("/api/sports/record", {"key": key, "on": True})[0], 200)
        self.assertEqual(self.store.get()["sports"]["guide"], [{"kind": "league", "key": self.EPL},
                                                               {"kind": "game", "key": key}])
        self.assertEqual(self.games()["Arsenal at Bournemouth"]["guide"]["by"], "league")
        # the league goes: the recorded game keeps its channel
        self.post("/api/sports/guide", {"kind": "league", "key": self.EPL, "on": False})
        self.assertEqual([c["name"] for c in channels.channels()], ["Bournemouth v Arsenal"])
        self.post("/api/sports/guide", {"kind": "league", "key": self.EPL, "on": True})
        self.assertEqual(self.post("/api/sports/record", {"key": key, "on": False})[0], 200)
        self.assertEqual(self.store.get()["sports"]["guide"], [{"kind": "league", "key": self.EPL}])

    def test_cancel_deletes_the_channels_dvr_job_coax_made(self):
        from app import channels_dvr
        from app.sports import record
        key = self.games()["Arsenal at Bournemouth"]["key"]
        self.post("/api/sports/record", {"key": key, "on": True})
        record.scheduled(key, "1797100000-6000")
        self.assertEqual(self.games()["Arsenal at Bournemouth"]["record"], {"state": "scheduled", "error": ""})
        with mock.patch.object(channels_dvr, "unschedule",
                               side_effect=channels_dvr.DvrError("could not reach Channels DVR")) as gone:
            status, out = self.post("/api/sports/record", {"key": key, "on": False})
        self.assertEqual(status, 502, out)
        self.assertIn(key, record.requests())      # kept, so Cancel can be pressed again
        with mock.patch.object(channels_dvr, "unschedule") as gone:
            self.assertEqual(self.post("/api/sports/record", {"key": key, "on": False})[0], 200)
        self.assertEqual(gone.call_args[0][1], "1797100000-6000")
        self.assertEqual(record.requests(), {})

    def test_cancel_under_the_key_the_game_had_before_a_better_source_took_it(self):
        from app import channels_dvr
        from app.sports import record
        key = self.games()["Arsenal at Bournemouth"]["key"]
        self.post("/api/sports/record", {"key": key, "on": True})
        record.scheduled(key, "1797100000-6000")
        old = "justwatch:9"     # the key the page was opened with
        with mock.patch.object(index, "renamed", lambda keys: {old: key} if old in keys else {}), \
                mock.patch.object(channels_dvr, "unschedule") as gone:
            self.assertEqual(self.post("/api/sports/record", {"key": old, "on": False})[0], 200)
        self.assertEqual(gone.call_args[0][1], "1797100000-6000")
        self.assertEqual(record.requests(), {})

    def test_refused(self):
        self.assertEqual(self.post("/api/sports/record", {"key": "espn:nope", "on": True})[0], 400)
        self.assertEqual(self.post("/api/sports/record", {"key": "", "on": True})[0], 400)
        self.assertEqual(self.post("/api/sports/record", {"key": "x", "on": "yes"})[0], 400)
        key = self.games()["Arsenal at Bournemouth"]["key"]
        with mock.patch("time.time", return_value=self.now + 3 * H):
            self.assertEqual(self.post("/api/sports/record", {"key": key, "on": True})[0], 400)
        self.assertEqual(self.post("/api/sports/record", {"key": "espn:nope", "on": False})[0], 200)
        # an untimed game (its start is 12:00 UTC of its date) can be recorded all that day
        untimed = [dict(g, timed=False) for g in index.followed((), (), [key])]
        with mock.patch.object(index, "followed", return_value=untimed), \
                mock.patch("time.time", return_value=self.now + 3 * H):
            self.assertEqual(self.post("/api/sports/record", {"key": key, "on": True})[0], 200)

    def test_over_the_cap_is_409_and_nothing_is_held(self):
        from app.sports import record
        key = self.games()["Arsenal at Bournemouth"]["key"]
        with mock.patch("app.sports.guide.check", return_value=(self.now, self.now + 24 * H, 51)):
            status, out = self.post("/api/sports/record", {"key": key, "on": True})
        self.assertEqual((status, out["count"]), (409, 51))
        self.assertEqual((self.store.get()["sports"]["guide"], record.requests()), ([], {}))


if __name__ == "__main__":
    unittest.main()
