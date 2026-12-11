"""The Sports page's routes over HTTP, with the real server and index on a scratch data folder."""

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


class SportsApiCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = os.path.join(tmp.name, "cache")
        os.mkdir(self.cache)
        patch = mock.patch.object(guide, "CACHE_DIR", self.cache)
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
        games = [game("1", "English Premier League", "soccer/eng.1", self.now + 2 * H, "Arsenal", "Bournemouth"),
                 game("2", "English FA Cup", "soccer/eng.fa", self.now + 5 * H, "Chelsea", "Arsenal", kind="cup")]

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

    def get(self, path, **query):
        status, body = self.request(path, **query)
        self.assertEqual(status, 200, body)
        return json.loads(body)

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

    def test_league_games_carry_only_safe_sources(self):
        self.seed()
        key = self.get("/api/sports")["sports"][0]["countries"][0]["leagues"][1]["key"]
        status, body = self.request("/api/sports/league", key=key)
        self.assertEqual(status, 200, body)
        for leak in ("somepass", "someuser", "777", "http://", "stream_id", "evidence"):
            self.assertNotIn(leak, body)
        data = json.loads(body)
        self.assertEqual(data["league"]["name"], "English Premier League")
        self.assertEqual(sorted(t["name"] for t in data["teams"]), ["Arsenal", "Bournemouth"])
        g = data["games"][0]
        self.assertEqual(set(g), {"key", "start", "stop", "title", "league", "teams", "badge", "sources"})
        self.assertEqual(g["badge"], "fastchannels")
        self.assertEqual(g["sources"], [{"provider": "FastChannels", "provider_kind": "fastchannels",
                                         "name": "Arsenal v. Bournemouth", "why": "broadcaster Peacock"}])

    def test_team_has_every_competition(self):
        self.seed()
        league = self.get("/api/sports")["sports"][0]["countries"][0]["leagues"][1]["key"]
        team = next(t for t in self.get("/api/sports/league", key=league)["teams"] if t["name"] == "Arsenal")
        data = self.get("/api/sports/team", key=team["key"])
        self.assertEqual(data["team"]["name"], "Arsenal")
        self.assertEqual([g["league"]["name"] for g in data["games"]], ["English Premier League", "English FA Cup"])
        self.assertIsNone(data["games"][1]["badge"])
        self.assertEqual(data["games"][1]["sources"], [])

    def test_search_ignores_case_and_accents(self):
        self.seed()
        data = self.get("/api/sports/search", q="ARSÉNAL")
        self.assertEqual(data["leagues"], [])
        self.assertEqual([(t["name"], t["sport"], t["league_names"]) for t in data["teams"]],
                         [("Arsenal", SOCCER, ["English FA Cup", "English Premier League"])])
        found = self.get("/api/sports/search", q="english")["leagues"]
        self.assertEqual([(x["name"], x["games"]) for x in found], [("English FA Cup", 1), ("English Premier League", 1)])
        self.assertEqual(self.get("/api/sports/search", q=" "), {"leagues": [], "teams": []})
        self.assertEqual(len(index.search("e", limit=1)["teams"]), 1)

    def test_unknown_key_is_404(self):
        self.seed()
        for path in ("/api/sports/league", "/api/sports/team"):
            status, body = self.request(path, key="nope")
            self.assertEqual(status, 404, body)
            self.assertIn("error", json.loads(body))
        self.assertEqual(self.request("/api/sports/league")[0], 404)


if __name__ == "__main__":
    unittest.main()
