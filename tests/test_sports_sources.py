"""app.sports.taxonomy and app.sports.sources against recorded answers (tests/fixtures/sports, trimmed from live
ESPN and TheSportsDB answers of Dec 11, 2026; the TV listing is TheSportsDB's published example). No network."""

import datetime
import json
import os
import tempfile
import unittest
import urllib.error
from unittest import mock

from app import guide
from app.guide import events, schedule
from app.sports import sources, taxonomy

FIX = os.path.join(os.path.dirname(__file__), "fixtures", "sports")
NOW = datetime.datetime(2026, 12, 11, 18, 0, tzinfo=datetime.timezone.utc)


def load(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return json.load(f)


ROUTES = {
    "https://sports.core.api.espn.com/v2/sports?limit=1000": "core-sports.json",
    "https://sports.core.api.espn.com/v2/sports/soccer/leagues?limit=1000": "core-leagues-soccer.json",
    "https://sports.core.api.espn.com/v2/sports/football/leagues?limit=1000": "core-leagues-football.json",
    "https://sports.core.api.espn.com/v2/sports/cricket/leagues?limit=1000": "core-leagues-cricket.json",
    "https://sports.core.api.espn.com/v2/sports/field-hockey/leagues?limit=1000": "core-leagues-empty.json",
    "https://sports.core.api.espn.com/v2/sports/lacrosse/leagues?limit=1000": "core-leagues-lacrosse.json",
    "https://sports.core.api.espn.com/v2/sports/lacrosse/leagues/nll": "core-league-lacrosse-nll.json",
    "https://sports.core.api.espn.com/v2/sports/soccer/leagues/eng.2": "core-league-soccer-eng.2.json",
    "https://sports.core.api.espn.com/v2/sports/soccer/leagues/uefa.champions":
        "core-league-soccer-uefa.champions.json",
    "https://sports.core.api.espn.com/v2/sports/football/leagues/nfl": "core-league-football-nfl.json",
    sources.SCOREBOARD % ("soccer/all", "20261212"): "soccer-all-20261212.json",
    sources.SCOREBOARD % ("mma/all", "20261212"): "empty-board.json",
    sources.SCOREBOARD % ("football/nfl", "20261212"): "football-nfl-20261213.json",
    sources.SCOREBOARD % ("lacrosse/nll", "20261212"): "lacrosse-nll-20261218.json",
    sources.HEADER % ("cricket", "20261212"): "cricket-header-20261212.json",
}


class Fake:
    def __init__(self, routes=ROUTES, fail=()):
        self.routes, self.fail, self.asked = routes, fail, []

    def __call__(self, url):
        self.asked.append(url)
        if url in self.fail or any(url.startswith(f[:-1]) for f in self.fail if f.endswith("*")):
            raise urllib.error.URLError("down")
        if url not in self.routes:
            raise urllib.error.HTTPError(url, 404, "not found", None, None)
        return load(self.routes[url])


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for patch in (mock.patch.object(guide, "CACHE_DIR", self.tmp.name),
                      mock.patch.object(events, "clock", lambda: NOW),
                      mock.patch.dict(schedule._failed, clear=True)):
            patch.start()
            self.addCleanup(patch.stop)


class TaxonomyTest(unittest.TestCase):
    def test_labels(self):
        self.assertEqual(taxonomy.sport_of("espn", "soccer"), "Unamerican Football")
        self.assertEqual(taxonomy.sport_of("espn", "football"), "American Football")
        self.assertEqual(taxonomy.sport_of("espn", "australian-football"), "Australian Rules")
        self.assertEqual(taxonomy.sport_of("espn", "racing"), "Motorsport")
        self.assertIsNone(taxonomy.sport_of("espn", "curling"))
        # every sport of ESPN's list (sports.core.api.espn.com/v2/sports, Dec 12, 2026) has a label
        for slug in ("australian-football", "baseball", "basketball", "cricket", "field-hockey", "football", "golf",
                     "hockey", "lacrosse", "mma", "racing", "rugby", "rugby-league", "soccer", "tennis",
                     "volleyball", "water-polo"):
            self.assertIn(taxonomy.sport_of("espn", slug), taxonomy.SPORTS, slug)
        self.assertEqual(taxonomy.sport_of("espn", "field-hockey"), "Field Hockey")
        self.assertEqual(taxonomy.sport_of("espn", "lacrosse"), "Lacrosse")
        self.assertEqual(taxonomy.sport_of("espn", "water-polo"), "Water Polo")
        self.assertEqual(taxonomy.sport_of("thesportsdb", "Soccer"), "Unamerican Football")
        self.assertEqual(taxonomy.sport_of("thesportsdb", "Fighting"), "Combat")
        self.assertEqual(taxonomy.sport_of("thesportsdb", "Ice Hockey"), "Hockey")
        self.assertNotIn("Soccer", taxonomy.SPORTS)
        for label in list(taxonomy._ESPN.values()) + list(taxonomy._SPORTSDB.values()):
            self.assertIn(label, taxonomy.SPORTS)

    def test_league_kind(self):
        self.assertEqual(taxonomy.league_kind("UEFA Champions League"), "international")
        self.assertEqual(taxonomy.league_kind("FIFA World Cup"), "international")
        self.assertEqual(taxonomy.league_kind("New Zealand tour of Australia 2026/27"), "international")
        self.assertEqual(taxonomy.league_kind("English FA Cup"), "cup")
        self.assertEqual(taxonomy.league_kind("Coupe de France"), "cup")
        self.assertEqual(taxonomy.league_kind("English League Championship"), "league")
        self.assertEqual(taxonomy.league_kind(""), "league")

    def test_espn_league_country_from_its_slug(self):
        # every soccer slug prefix in ESPN's league list of Dec 11, 2026 resolves: a country, or "" for international
        prefixes = ("eng esp usa ger ita fra ned sco aus por tur mex rus bel aut gre jpn swe den nor arg bra chi uru "
                    "col per par ecu ven bol crc gua slv rsa ksa chn hon ind can kor fifa uefa conmebol concacaf afc "
                    "caf aff global club friendly nonfifa campeones").split()
        for p in prefixes:
            self.assertIsNotNone(taxonomy.espn_country("soccer/%s.1" % p), p)
        self.assertEqual(taxonomy.espn_country("soccer/kor.1"), "South Korea")
        self.assertEqual(taxonomy.espn_country("soccer/jpn.1"), "Japan")
        self.assertEqual(taxonomy.espn_country("soccer/eng.2"), "England")
        self.assertEqual(taxonomy.espn_country("soccer/usa.1"), "United States")
        self.assertEqual(taxonomy.espn_country("soccer/usa.nwsl"), "United States")   # ESPN's detail says "USA"
        for intl in ("uefa.champions", "fifa.world", "conmebol.libertadores", "afc.champions", "global.finalissima"):
            self.assertEqual(taxonomy.espn_country("soccer/" + intl), "", intl)
        self.assertEqual(taxonomy.espn_country("basketball/nba-summer-las-vegas"), "United States")
        self.assertEqual(taxonomy.espn_country("baseball/dominican-winter-league"), "Dominican Republic")
        self.assertIsNone(taxonomy.espn_country("soccer/xyz.1"))
        self.assertIsNone(taxonomy.espn_country("cricket/8044"))
        self.assertIsNone(taxonomy.espn_country(""))
        mls = sources._league("soccer", {"slug": "usa.1", "id": "770", "name": "MLS"})
        self.assertEqual((mls["country"], mls["kind"]), ("United States", "league"))
        kings = sources._league("soccer", {"slug": "ksa.kings.cup", "name": "Saudi King's Cup",
                                           "country": {"name": "Saudi Arabia"}})
        self.assertEqual((kings["country"], kings["kind"]), ("Saudi Arabia", "cup"))


class NamedCountryTest(unittest.TestCase):
    """ESPN's cricket leagues still filed under International on Dec 11, 2026, and the rule for every sport."""

    def test_cricket_leagues_by_name(self):
        for name, country in (
                ("Big Bash League", "Australia"), ("KFC Big Bash League 2026/27", "Australia"),
                ("Women's Big Bash League", "Australia"), ("Sheffield Shield", "Australia"),
                ("Marsh One-Day Cup", "Australia"), ("Metro Bank One-Day Cup", "England"),
                ("CSA One-Day Cup", "South Africa"),
                ("CSA 3-Day Series Division 2", "South Africa"), ("CSA 4-Day Series Division 1", "South Africa"),
                ("CSA Women Pro50 Series", "South Africa"), ("SA20", "South Africa"), ("Logan Cup", "Zimbabwe"),
                ("New Zealand Cricket Women's One Day Competition", "New Zealand"), ("Super Smash", "New Zealand"),
                ("Plunket Shield", "New Zealand"), ("Hong Kong Women's All Stars T20 Series", "Hong Kong"),
                ("Indian Street Premier League", "India"), ("Indian Premier League", "India"), ("IPL", "India"),
                ("Women's Premier League", "India"), ("Ranji Trophy", "India"), ("Vijay Hazare Trophy", "India"),
                ("Syed Mushtaq Ali Trophy", "India"), ("Duleep Trophy", "India"),
                ("Prime Minister Cup Women's National Cricket Tournament", "Nepal"),
                ("International League T20", "United Arab Emirates"), ("County Championship Division One", "England"),
                ("The Hundred Men's Competition", "England"), ("Vitality Blast", "England"), ("T20 Blast", "England"),
                ("Pakistan Super League", "Pakistan"), ("Bangladesh Premier League", "Bangladesh"),
                ("Caribbean Premier League", "West Indies"),
                ("India Women tour of South Africa 2026/27", ""), ("ICC Men's T20 World Cup", ""),
                ("Diplomatic Cup", "")):
            self.assertEqual(taxonomy.cricket_country(events._key(name)), country, name)

    def test_a_name_that_starts_with_a_country_is_that_countrys(self):
        for name, country in (
                ("New Zealand Cricket Women's One Day Competition", "New Zealand"),
                ("Indian Street Premier League", "India"), ("Hong Kong Women's All Stars T20 Series", "Hong Kong"),
                ("Japan Rugby League One", "Japan"), ("French Top 14", "France"), ("Dutch Darts Masters", "Netherlands"),
                ("South African Open", "South Africa"), ("Sri Lankan Premier League", "Sri Lanka"),
                # national teams, or no country in front
                ("New Zealand tour of Australia 2026/27", ""), ("India Women tour of South Africa 2026/27", ""),
                ("New Zealand in Australia 2026-27", ""), ("England v Australia", ""),
                ("Australia A vs India A", ""), ("Afghanistan Tri-Series", ""), ("Chinese Taipei League", "Taiwan"),
                ("Premier League", ""), ("Asian Tour", ""), ("Georgia Open", ""), ("", "")):
            self.assertEqual(taxonomy.leading_country(events._key(name)), country, name)


class RacingTest(unittest.TestCase):
    F1 = {"sport": "racing", "slug": "f1", "id": "2030", "name": "Formula 1", "country": "", "kind": "league"}

    def test_f1_weekend_is_one_game_per_session(self):
        event = load("racing-f1-20260501.json")["events"][0]
        games = sources._espn_games(event, "racing", self.F1)
        self.assertEqual([(g["id"], g["title"], g["start"], g["stop"]) for g in games], [
            ("401839053", "Crypto.com Miami Grand Prix Practice 1", 1777651200, None),
            ("401839054", "Crypto.com Miami Grand Prix Sprint Shootout", 1777667400, None),
            ("401839055", "Crypto.com Miami Grand Prix Sprint", 1777737600, None),
            ("401839056", "Crypto.com Miami Grand Prix Qualifying", 1777752000, None),
            ("401839057", "Crypto.com Miami Grand Prix Race", 1777827600, None)])
        self.assertEqual({(g["sport"], g["league_id"], tuple(g["teams"])) for g in games},
                         {("Motorsport", "racing/f1", ())})
        self.assertEqual(games[0]["broadcasts"], [{"country": "US", "name": "Apple TV", "kind": "tv"}])

    def test_a_race_without_typed_sessions_is_one_game(self):
        event = load("racing-nascar-20260215.json")["events"][0]
        games = sources._espn_games(event, "racing", dict(self.F1, slug="nascar-premier", name="NASCAR Cup Series"))
        self.assertEqual([(g["id"], g["title"]) for g in games], [("202602150001", "Daytona 500")])


class EspnLeaguesTest(Base):
    def test_enumerates_and_caches(self):
        fake = Fake()
        leagues = sources.espn_leagues(fake)
        by_slug = {l["slug"]: l for l in leagues}
        self.assertEqual(set(by_slug), {"eng.2", "uefa.champions", "nfl", "nll"})
        self.assertEqual(by_slug["eng.2"], {"sport": "soccer", "slug": "eng.2", "id": "3914",
                                            "name": "English League Championship", "abbreviation": "EFL Championship",
                                            "country": "England", "kind": "league"})
        self.assertEqual((by_slug["uefa.champions"]["kind"], by_slug["uefa.champions"]["country"]), ("international", ""))
        self.assertEqual(by_slug["nfl"]["country"], "United States")
        self.assertEqual(by_slug["nll"]["country"], "United States")     # US and Canada, filed like the NHL
        again = Fake(fail=("https://*",))
        self.assertEqual(sources.espn_leagues(again), leagues)
        self.assertEqual(again.asked, [])

    def test_failure_is_none_then_old_copy(self):
        self.assertIsNone(sources.espn_leagues(Fake(fail=("https://*",))))
        schedule._failed.clear()
        leagues = sources.espn_leagues(Fake())
        with mock.patch.object(events, "clock", lambda: NOW + datetime.timedelta(days=8)):
            self.assertEqual(sources.espn_leagues(Fake(fail=("https://*",))), leagues)

    def test_an_empty_answer_never_replaces_the_list(self):
        leagues = sources.espn_leagues(Fake())
        with mock.patch.object(events, "clock", lambda: NOW + datetime.timedelta(days=8)):
            self.assertEqual(sources.espn_leagues(lambda url: {}), leagues)     # 200, no items
        schedule._failed.clear()
        self.assertEqual(sources.espn_leagues(Fake(fail=("https://*",))), leagues)  # the file still has them

    def test_partial_list_is_asked_again(self):
        fake = Fake(fail=("https://sports.core.api.espn.com/v2/sports/football/leagues/nfl",))
        self.assertEqual({l["slug"] for l in sources.espn_leagues(fake)}, {"eng.2", "uefa.champions", "nll"})
        schedule._failed.clear()
        self.assertIn("nfl", {l["slug"] for l in sources.espn_leagues(Fake())})


    def test_a_partial_list_keeps_the_old_copy_of_a_league_not_answered(self):
        sources.espn_leagues(Fake())
        failing = Fake(fail=("https://sports.core.api.espn.com/v2/sports/soccer/leagues/eng.2",))
        with mock.patch.object(events, "clock", lambda: NOW + datetime.timedelta(days=8)):
            self.assertEqual({l["slug"] for l in sources.espn_leagues(failing)},
                             {"eng.2", "uefa.champions", "nfl", "nll"})

class EspnDayTest(Base):
    def test_matchup_keeps_the_event_name_rankings_and_overall_records_only(self):
        home = {"team": {"displayName": "Otters"}, "homeAway": "home", "curatedRank": {"current": 5},
                "records": [{"type": "home", "summary": "2-0"}, {"type": "total", "summary": "10-2"}]}
        away = {"team": {"displayName": "Badgers"}, "homeAway": "away", "curatedRank": {"current": 99},
                "records": [{"type": "ytd", "summary": "9-3-1"}]}
        comp = {"competitors": [away, home], "notes": [{"type": "event", "headline": "Playoff semifinal"}]}
        e = {"id": "1", "date": "2026-12-19T20:00Z", "competitions": [comp], "week": {"number": 1}}
        game = sources._espn_game(e, "football", None)
        self.assertEqual(game["preview"], "Playoff semifinal. No. 5 Otters (10-2) vs. Badgers (9-3-1).")
        comp["notes"] = []
        e["season"] = {"slug": "regular-season"}
        self.assertTrue(sources._espn_game(e, "football", None)["preview"].startswith("Week 1. "))
        comp["status"] = {"type": {"state": "post"}}
        self.assertNotIn("10-2", sources._espn_game(e, "football", None).get("preview", ""))

    def test_game_venue_when_present(self):
        nfl = load("football-nfl-20261213.json")["events"][0]
        venue = {"fullName": "Otter Hall", "address": {"city": "Seattle", "state": "WA"}}
        event = dict(nfl, competitions=[dict(nfl["competitions"][0], venue=venue)])
        self.assertEqual(sources._espn_game(event, "football", None)["place"], "Otter Hall, Seattle, WA")

    def test_day(self):
        games = {g["title"]: g for g in sources.espn_day("20261212", Fake())}
        efl = games["Middlesbrough at Preston North End"]
        self.assertEqual(efl["sport"], "Unamerican Football")
        self.assertEqual((efl["league"], efl["league_id"], efl["country"], efl["kind"]),
                         ("English League Championship", "soccer/eng.2", "England", "league"))
        self.assertEqual(efl["start"], int(datetime.datetime(2026, 12, 12, 12, 30, tzinfo=datetime.timezone.utc).timestamp()))
        self.assertIsNone(efl["stop"])
        self.assertEqual([t["name"] for t in efl["teams"]], ["Middlesbrough", "Preston North End"])
        self.assertEqual(efl["broadcasts"], [{"country": "US", "name": "Paramount+", "kind": "streaming"}])
        # A league missing from the league list falls back to the game's own note.
        epl = games["Brentford at Fulham"]
        self.assertEqual((epl["league"], epl["league_id"]), ("English Premier League", ""))
        self.assertEqual([t["name"] for t in epl["teams"]], ["Brentford", "Fulham"])
        nfl = games["Kansas City Chiefs at Cincinnati Bengals"]
        self.assertEqual((nfl["sport"], nfl["country"], nfl["league_id"]), ("American Football", "United States", "football/nfl"))
        self.assertEqual(nfl["broadcasts"], [{"country": "US", "name": "Fox", "kind": "tv"}])
        nll = games["Saskatchewan Rush at Toronto Rock"]     # ESPN's NLL board of Dec 18, 2026
        self.assertEqual((nll["sport"], nll["country"], nll["league"], nll["league_id"], nll["kind"]),
                         ("Lacrosse", "United States", "National Lacrosse League", "lacrosse/nll", "league"))
        self.assertEqual([t["name"] for t in nll["teams"]], ["Saskatchewan Rush", "Toronto Rock"])
        cricket = games["Australia v New Zealand"]
        self.assertEqual((cricket["sport"], cricket["kind"], cricket["country"]), ("Cricket", "international", ""))
        self.assertIsNotNone(cricket["stop"])
        self.assertEqual(len(cricket["teams"]), 2)
        for g in games.values():
            self.assertEqual(set(g), {"source", "id", "sport", "country", "league", "league_id", "kind", "start",
                                      "stop", "title", "teams", "broadcasts"})

    def test_final_is_read_from_the_status(self):
        nfl = load("football-nfl-20261213.json")["events"][0]
        self.assertNotIn("final", sources._espn_game(nfl, "football", None))        # STATUS_SCHEDULED
        done = {"type": {"completed": True, "name": "STATUS_FINAL", "state": "post"}}
        over = dict(nfl, status=done, competitions=[dict(nfl["competitions"][0], status=done)])
        self.assertIs(sources._espn_game(over, "football", None)["final"], True)
        live = {"type": {"completed": False, "name": "STATUS_IN_PROGRESS", "state": "in"}}
        self.assertNotIn("final", sources._espn_game(
            dict(nfl, status=live, competitions=[dict(nfl["competitions"][0], status=live)]), "football", None))
        # the header's cricket events: "status" is text beside a fullStatus object
        cricket = load("cricket-header-20261212.json")["sports"][0]["leagues"][0]["events"][0]
        self.assertNotIn("final", sources._espn_game(cricket, "cricket", None))     # stumps: state "in"
        self.assertIs(sources._espn_game(dict(cricket, status="post"), "cricket", None)["final"], True)

    def test_fight_card_status_belongs_to_the_event(self):
        done = {"type": {"state": "post", "completed": True}}
        canceled = {"type": {"name": "STATUS_CANCELED"}}
        main = {"status": {"type": {"state": "pre"}}}
        for sport in ("mma", "boxing"):
            event = {"id": "1", "date": "2026-12-19T20:00Z", "name": "Title Fight",
                     "competitions": [{"status": done}, main]}
            live = dict(event, status={"type": {"state": "in"}})
            self.assertNotIn("final", sources._espn_game(live, sport, None))
            event["competitions"][0]["status"] = canceled
            self.assertNotIn("gone", sources._espn_game(event, sport, None))
            self.assertTrue(sources._espn_game(dict(event, status=done), sport, None)["final"])
            self.assertEqual(sources._espn_game(dict(event, status=canceled), sport, None), {"gone": True, "id": "1"})

    def test_header_status_as_text(self):
        # ESPN's header gives a cricket event "status": "post" (text) beside a fullStatus object
        event = load("cricket-header-20261212.json")["sports"][0]["leagues"][0]["events"][0]
        g = sources._espn_game(dict(event, status="pre"), "cricket", None)
        self.assertEqual(g["title"], "South Africa Women v India Women")
        cancelled = dict(event, status="post", fullStatus={"type": {"name": "STATUS_CANCELED"}})
        self.assertEqual(sources._espn_game(cancelled, "cricket", None), {"gone": True, "id": str(event["id"])})

    def test_empty_day_and_failures(self):
        empty = {u: r for u, r in ROUTES.items() if "dates=" not in u}
        for u in (sources.SCOREBOARD % ("soccer/all", "20261220"), sources.SCOREBOARD % ("mma/all", "20261220"),
                  sources.SCOREBOARD % ("football/nfl", "20261220"), sources.SCOREBOARD % ("lacrosse/nll", "20261220")):
            empty[u] = "empty-board.json"
        empty[sources.HEADER % ("cricket", "20261220")] = "cricket-header-20261212.json"   # matches end before
        self.assertEqual(sources.espn_day("20261220", Fake(empty)), [])
        sources.espn_leagues(Fake())
        self.assertIsNone(sources.espn_day("20261212", Fake(fail=("https://site*",))))
        some = sources.espn_day("20261212", Fake(fail=(sources.SCOREBOARD % ("soccer/all", "20261212"),)))
        self.assertIn("Kansas City Chiefs at Cincinnati Bengals", [g["title"] for g in some])


    def test_a_429_beside_answered_boards_marks_espn_busy(self):
        sources.espn_leagues(Fake())
        busy = Fake()
        url = sources.SCOREBOARD % ("soccer/all", "20261212")

        def fetch(u):
            if u == url:
                raise urllib.error.HTTPError(u, 429, "too many", None, None)
            return busy(u)
        some = sources.espn_day("20261212", fetch)
        self.assertIn("Kansas City Chiefs at Cincinnati Bengals", [g["title"] for g in some])
        self.assertTrue(sources.busy("espn"))
        self.assertEqual(sources.why["espn"], "HTTP 429")
        self.assertIsNone(sources.espn_day("20261213", busy))       # not asked while busy
        self.assertFalse([u for u in busy.asked if "dates=20261213" in u])

class SportsDbTest(unittest.TestCase):
    def test_a_date_only_us_card_needs_one_matching_broadcast_and_its_page(self):
        row = {"idEvent": "76", "strTimestamp": "2026-12-19T00:00:00", "strTime": "00:00:00",
               "strSport": "Fighting", "strCountry": "United States", "strLeague": "GCW",
               "strEvent": "Highest In The Room 5", "strCity": "Los Angeles"}
        show = {"url": "/watch/5/", "name": "GCW: Highest in the Room 5", "start": "2026-12-20T04:00:00Z"}
        page = dict(show, image="https://img/show.jpg", place="Wrong city")
        site = events.Trillertv(offline=True)

        def read(listings, facts=page, event=row):
            site._kept = {"events": listings, "pages": {show["url"]: facts}}
            return sources.sportsdb_day("123", "20261219", lambda url: {"events": [event]}, triller=site)[0]

        short = dict(show, name="TNA Rebellion")
        one_word = read([short], short, dict(row, strLeague="TNA", strEvent="Rebellion"))
        self.assertEqual(one_word["start"], sources._unix(short["start"]))
        self.assertFalse(read([short], short, dict(row, strLeague="TNA Rebellion", strEvent=""))["timed"])

        game = read([show])
        self.assertTrue(game.get("timed", True))
        self.assertEqual((game["start"], game["image"], game["place"]),
                         (sources._unix(show["start"]), page["image"], "Los Angeles"))
        for missed in (read([]), read([show, dict(show, url="/watch/other/")]), read([show], {}),
                       read([show], dict(page, start="2026-12-20T05:00:00Z")),
                       read([show], event=dict(row, strEvent="Highest In The Room 6")),
                       read([show], event=dict(row, strLeague="Other")),
                       read([show], event=dict(row, strTimestamp="2026-12-20T00:00:00"))):
            self.assertFalse(missed["timed"])
            self.assertEqual(missed["image"], "")

    def test_schedule_details_discard_addresses_and_invalid_artwork(self):
        row = {"idEvent": "1", "strTimestamp": "2026-12-12T20:00:00", "strSport": "Fighting",
               "strDescriptionEN": "A title fight. http://example.com/live/name/pass/1.ts", "strVenue": "Arena",
               "strThumb": "javascript:alert(1)", "strPoster": "https://img/poster.jpg"}
        g = sources._sportsdb_game(row)
        self.assertEqual((g["desc"], g["place"], g["image"]), ("A title fight.", "Arena", "https://img/poster.jpg"))
        self.assertEqual(sources._sportsdb_game(dict(row, strPoster="https://user:pass@img/1"))["image"], "")

    def test_search_encodes_the_public_fixture_and_uses_alternate_art(self):
        row = {"idEvent": "321", "strSport": "Tennis", "strEvent": "Doubles Finals",
               "strTimestamp": "2026-12-12T11:00:00", "strBanner": "https://img/tennis.jpg"}
        fetch = mock.Mock(return_value={"event": [row]})
        result, = sources.sportsdb_search("k", "A & B vs C / D", "20261212", fetch)
        self.assertEqual(result["image"], row["strBanner"])
        self.assertTrue(fetch.call_args.args[0].endswith("searchevents.php?e=A_%26_B_vs_C_%2F_D&d=2026-12-12"))
        self.assertIsNone(sources.sportsdb_search("", "Finals", "20261212", fetch))
        fetch.assert_called_once()

    def test_day(self):
        asked = []

        def fetch(url):
            asked.append(url)
            return load("sportsdb-eventsday-2026-12-12.json")
        games = sources.sportsdb_day("123", "20261212", fetch)
        self.assertEqual(asked, ["https://www.thesportsdb.com/api/v1/json/123/eventsday.php?d=2026-12-12"])
        army = next(g for g in games if g["title"] == "Army vs Navy")
        self.assertEqual((army["source"], army["sport"], army["league"]), ("thesportsdb", "American Football",
                                                                           "NCAA Division 1 Football"))
        self.assertEqual([t["name"] for t in army["teams"]], ["Navy", "Army"])
        self.assertEqual(army["start"], int(datetime.datetime(2026, 12, 12, 20, tzinfo=datetime.timezone.utc).timestamp()))
        self.assertNotIn("timed", army)
        self.assertEqual(sources.sportsdb_day("123", "20261212", lambda url: {"events": None}), [])
        self.assertIsNone(sources.sportsdb_day("123", "20261212", Fake(fail=("https://*",))))
        self.assertIsNone(sources.sportsdb_day("", "20261212", fetch))

    def test_every_sport_of_thesportsdb_has_a_label(self):
        # all_sports.php with the premium key, Dec 12, 2026; Gambling is no sport
        for name in ("Soccer", "Motorsport", "Fighting", "Baseball", "Basketball", "American Football", "Ice Hockey",
                     "Golf", "Rugby", "Tennis", "Cricket", "Cycling", "Australian Football", "ESports", "Volleyball",
                     "Netball", "Handball", "Snooker", "Field Hockey", "Darts", "Athletics", "Badminton", "Climbing",
                     "Equestrian", "Gymnastics", "Shooting", "Extreme Sports", "Table Tennis", "Multi Sports",
                     "Watersports", "Weightlifting", "Skiing", "Skating", "Wintersports", "Lacrosse", "Gaelic"):
            self.assertIn(taxonomy.sport_of("thesportsdb", name), taxonomy.SPORTS, name)
        self.assertIsNone(taxonomy.sport_of("thesportsdb", "Gambling"))
        for name, label in (("Skiing", "Winter Sports"), ("Skating", "Winter Sports"), ("Wintersports", "Winter Sports"),
                            ("ESports", "Esports"), ("Gaelic", "Gaelic Games"), ("Watersports", "Water Sports"),
                            ("Lacrosse", "Lacrosse"), ("Field Hockey", "Field Hockey")):
            self.assertEqual(taxonomy.sport_of("thesportsdb", name), label)

    def test_new_sports_of_a_real_day(self):
        # TheSportsDB's skiing, athletics and lacrosse rows of Dec 12 to 19, 2026 (premium key)
        games = {g["title"]: g for g in map(sources._sportsdb_game, load("sportsdb-eventsday-new-sports.json")["events"])}
        pursuit = games["Womens 10km Pursuit"]
        self.assertEqual((pursuit["sport"], pursuit["league"], pursuit["kind"], pursuit["country"], pursuit["teams"]),
                         ("Winter Sports", "Biathlon World Cup", "international", "", []))
        self.assertNotIn("timed", pursuit)
        sprint = games["Mens Sprint Free"]
        self.assertIs(sprint["timed"], False)     # 00:00:00 without sides: a date alone
        self.assertEqual(sprint["league"], "FIS Cross-Country Ski World Cup")    # answered " FIS Cross-Country ..."
        road = games["Mens Sharqiyah International 5km"]
        # a World Athletics tour stop is international, not a league of each host (Saudi Arabia, Thailand)
        self.assertEqual((road["sport"], road["kind"], road["country"]), ("Athletics", "international", ""))
        rock = games["Toronto Rock vs Saskatchewan Rush"]
        self.assertEqual((rock["sport"], [t["name"] for t in rock["teams"]]),
                         ("Lacrosse", ["Saskatchewan Rush", "Toronto Rock"]))

    def test_a_date_without_a_time_is_untimed(self):
        noon = int(datetime.datetime(2026, 12, 5, 12, tzinfo=datetime.timezone.utc).timestamp())
        events = load("sportsdb-eventsday-2026-12-05-motorsport.json")["events"]
        f2 = sources._sportsdb_game(events[2])      # strTime "00:00:00", as answered on Dec 11, 2026
        self.assertEqual((f2["title"], f2["start"], f2["timed"]), ("Abu Dhabi Sprint Race", noon, False))
        self.assertNotIn("timed", sources._sportsdb_game(events[0]))
        bare = sources._sportsdb_game(dict(events[2], strTime=None, strTimestamp=None))
        self.assertEqual((bare["start"], bare["timed"]), (noon, False))
        # midnight UTC is 19:00 Eastern: a game with two sides and a time given is at midnight
        nba = dict(events[2], strSport="Basketball", strHomeTeam="Knicks", strAwayTeam="Bulls")
        self.assertEqual(sources._sportsdb_game(nba)["start"], noon - 12 * 3600)
        self.assertNotIn("timed", sources._sportsdb_game(nba))
        self.assertIs(sources._sportsdb_game(dict(nba, strTime=""))["timed"], False)

    def test_http_status_is_logged_without_the_key_and_429_backs_off(self):
        asked = []

        def refuse(code):
            def fetch(url, headers=None):
                asked.append(url)
                raise urllib.error.HTTPError(url, code, "refused", {}, None)
            return fetch
        patches = [mock.patch.dict(schedule._failed, clear=True), mock.patch.object(events, "clock", lambda: NOW)]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with self.assertLogs("coax.sports.sources", "WARNING") as logs:
            self.assertIsNone(sources.sportsdb_day("secretkey", "20261225", refuse(500)))
        self.assertIn("day 20261225 not read (HTTP 500)", logs.output[0])
        self.assertNotIn("secretkey", logs.output[0])
        with self.assertLogs("coax.sports.sources", "WARNING") as logs:
            self.assertIsNone(sources.sportsdb_day("secretkey", "20261225", refuse(429)))
        self.assertIn("HTTP 429", logs.output[0])
        self.assertNotIn("secretkey", logs.output[0])
        self.assertEqual(sources.why["thesportsdb"], "HTTP 429")
        del asked[:]
        self.assertIsNone(sources.sportsdb_day("secretkey", "20261212", refuse(429)))     # not asked: backing off
        self.assertIsNone(sources.sportsdb_tv("secretkey", "20261212", refuse(429)))
        self.assertIsNone(sources.sportsdb_event("secretkey", "1234", refuse(429)))
        self.assertEqual(asked, [])
        later = NOW + datetime.timedelta(seconds=schedule.FAIL_SECONDS)
        with mock.patch.object(events, "clock", lambda: later):
            self.assertTrue(sources.sportsdb_day("secretkey", "20261212",
                                                 lambda url: load("sportsdb-eventsday-2026-12-12.json")))

    def test_day_at_the_most_one_answer_holds_is_logged(self):
        row = load("sportsdb-eventsday-2026-12-12.json")["events"][0]
        full = {"events": [dict(row, idEvent=str(i)) for i in range(sources.SPORTSDB_DAY_MOST)]}
        with self.assertLogs("coax.sports.sources", "WARNING") as logs:
            self.assertEqual(len(sources.sportsdb_day("paid", "20261212", lambda url: full)), sources.SPORTSDB_DAY_MOST)
        self.assertIn("1500 games, the most one answer holds", logs.output[0])

    def test_tv(self):
        seen = []

        def fetch(url):
            seen.append(url)
            return load("sportsdb-eventstv-2026-12-12.json")
        tv = sources.sportsdb_tv("paid", "20261212", fetch)
        self.assertEqual(seen, ["https://www.thesportsdb.com/api/v1/json/paid/eventstv.php?d=2026-12-12"])
        self.assertEqual(tv["2647308"], [{"country": "United Kingdom", "name": "Amazon Prime Video UK", "kind": "tv"},
                                         {"country": "USA", "name": "NBA League Pass", "kind": "tv"}])
        self.assertEqual(len(tv), 3)
        self.assertEqual(sources.sportsdb_tv("123", "20261212", fetch), {})
        self.assertEqual(sources.sportsdb_tv("3", "20261212", fetch), {})
        self.assertEqual(sources.sportsdb_tv("", "20261212", fetch), {})
        self.assertEqual(len(seen), 1)

        def down(url):
            raise urllib.error.URLError("down")
        self.assertIsNone(sources.sportsdb_tv("paid", "20261212", down))

    def test_tv_reads_go_through_the_gate_and_cool_down_on_429(self):
        """The TV listings go through the shared gate like every TheSportsDB read: after a 429 (with the
        server's Retry-After) the next read is refused by the gate without a request being sent, so a
        burst of TV reads cannot re-trigger the lock-out a day read just took (Dec 12, 2026 log)."""
        schedule._sportsdb_next = schedule._sportsdb_cool = 0.0
        self.addCleanup(lambda: setattr(schedule, "_sportsdb_next", 0.0))
        self.addCleanup(lambda: setattr(schedule, "_sportsdb_cool", 0.0))
        patch = mock.patch.dict(schedule._failed, clear=True)      # the 429 below stamps the source backoff
        patch.start()
        self.addCleanup(patch.stop)
        asked = []

        def busy(url, timeout=5):
            asked.append(url)
            raise urllib.error.HTTPError(url, 429, "Too Many Requests",
                                         {"Retry-After": "300"}, None)
        with mock.patch.object(events, "_espn_json", side_effect=busy):
            self.assertIsNone(sources.sportsdb_tv("paid", "20240622"))
        self.assertEqual(len(asked), 1)
        self.assertIn("eventstv.php", asked[0])     # the v1 listings read, through the gate's fetch
        del asked[:]
        schedule._failed.pop(("sports", "thesportsdb"), None)        # the source backoff cleared...
        self.assertIsNone(sources.sportsdb_tv("paid", "20240622"))   # ...the gate still refuses, no request sent
        self.assertEqual(asked, [])


if __name__ == "__main__":
    unittest.main()
