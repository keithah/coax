"""app.sports.index with fake source functions: no network."""

import datetime
import json
import os
import shutil
import random
import tempfile
import time
import unittest
from unittest import mock

from app import guide
from app.guide import events
from app.sports import details, index, match, sources

NOW = 1797012000    # Dec 11, 2026 18:00 UTC
H, D = 3600, 86400
SOCCER = "Unamerican Football"


def game(source, gid, league, league_id, start, away, home, kind="league", country="England", casts=()):
    return {"source": source, "id": gid, "sport": SOCCER, "country": country, "league": league,
            "league_id": league_id, "kind": kind, "start": start, "stop": None, "title": "%s at %s" % (away, home),
            "teams": [{"name": away[0], "id": away[1], "logo": ""}, {"name": home[0], "id": home[1], "logo": "w.png"}],
            "broadcasts": list(casts)}


ONE = game("espn", "1", "English League One", "soccer/eng.3", NOW + 2 * H, ("Leyton Orient", "11"),
           ("Wrexham", "12"), casts=[{"country": "US", "name": "ESPN+", "kind": "streaming"}])
PREM = game("espn", "2", "English Premier League", "soccer/eng.1", NOW + 3 * H, ("Arsenal", "21"),
            ("Bournemouth", "22"))
CUP = game("espn", "3", "English FA Cup", "soccer/eng.fa", NOW + 2 * D, ("Chelsea", "31"), ("Wrexham", "12"),
           kind="cup")
SDB = game("thesportsdb", "900", "English League One", "4396", NOW + 2 * H + 600, ("Leyton Orient", "a1"),
           ("FC Wrexham", "a2"))


class Fakes:
    def __init__(self):
        self.espn = {"20261211": [ONE, PREM], "20261213": [CUP]}
        self.sdb = {"20261211": [SDB]}
        self.tv = {"20261211": {"900": [{"country": "United Kingdom", "name": "Sky Sports", "kind": "tv"}]}}
        self.matched = None

    def sources(self):
        return {"espn": lambda day: self.espn.get(day, []) if self.espn is not None else None,
                "sportsdb": lambda key, day: self.sdb.get(day, []) if self.sdb is not None else None,
                "sportsdb_tv": lambda key, day: self.tv.get(day, {}),
                "match": self.match, "badge": lambda found: "iptv" if found else None}

    def match(self, config, games):
        self.matched = games
        return {g["key"]: [{"provider": "P", "provider_kind": "iptv", "name": g["title"], "why": "test"}]
                for g in games if "Arsenal" in g["title"]}


class SportsIndexTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.old, guide.CACHE_DIR = guide.CACHE_DIR, self.dir
        self.fakes = Fakes()
        self.refresh(NOW)

    def tearDown(self):
        guide.CACHE_DIR = self.old
        shutil.rmtree(self.dir)

    def refresh(self, now):
        index.refresh({"thesportsdb_key": "k"}, now=now, sources=self.fakes.sources(), sleep=lambda s: None)

    def test_merges_fc_wrexham_and_wrexham(self):
        found = index.games(NOW, NOW + D)
        self.assertEqual([g["key"] for g in found], ["espn:1", "espn:2"])
        one = found[0]
        self.assertEqual([t["key"] for t in one["teams"]],
                         ["unamerican-football/england/leyton-orient", "unamerican-football/england/wrexham"])
        self.assertEqual({(b["name"], b["source"]) for b in one["broadcasts"]},
                         {("ESPN+", "espn"), ("Sky Sports", "thesportsdb")})
        self.assertEqual(one["league"], {"key": "unamerican-football/england/english-league-one",
                                         "name": "English League One"})

    def test_cup_game_follows_the_team(self):
        wrex = index.team("unamerican-football/england/wrexham")
        self.assertEqual(wrex["team"]["logo"], "w.png")
        self.assertEqual([(g["key"], g["league"]["name"]) for g in wrex["games"]],
                         [("espn:1", "English League One"), ("espn:3", "English FA Cup")])
        self.assertIsNone(index.team("nope"))

    def test_merged_game_keeps_the_schedule_details_across_refreshes(self):
        self.fakes.espn["20261211"] = [dict(ONE, place="Otter Hall", preview="Team records."),
                                      dict(PREM, preview="Week 15.", place="Badger Bowl")]
        self.fakes.sdb["20261211"] = [dict(SDB, place="Other Hall", desc="A rematch.", image="https://img/game.jpg")]
        self.refresh(NOW + H)
        self.fakes.sdb = None   # next refresh keeps the last answer
        self.refresh(NOW + 2 * H)
        g = index.games(NOW, NOW + D)[0]
        self.assertEqual(g["key"], "espn:1")
        self.assertEqual(g["details"], {"desc": "A rematch. At Otter Hall.", "image": "https://img/game.jpg"})
        self.assertEqual(index.games(NOW, NOW + D)[1]["details"]["desc"], "Week 15. At Badger Bowl.")

    def test_partial_schedule_answers_fill_each_other_only_for_the_same_event(self):
        self.fakes.sdb["20261211"] = [dict(SDB, desc="Opening round.", image="https://img/one.jpg")]
        self.refresh(NOW + H)
        self.fakes.sdb["20261211"] = [dict(SDB, desc="", place="Otter Hall", image="https://img/two.jpg")]
        self.refresh(NOW + 2 * H)
        self.assertEqual(index.games(NOW, NOW + D)[0]["details"],
                         {"desc": "Opening round. At Otter Hall.", "image": "https://img/two.jpg"})
        self.fakes.sdb["20261211"] = [dict(SDB, title="A different match", start=NOW + 5 * H)]
        self.refresh(NOW + 3 * H)
        self.assertEqual(index.games(NOW + 5 * H, NOW + D)[0]["details"], {"desc": "", "image": ""})

    def test_sparse_ppv_uses_the_exact_event_and_keeps_the_result(self):
        row = {"idEvent": "1234", "strSport": "Fighting", "strLeague": "AEW", "strEvent": "Worlds End",
               "strTimestamp": "2026-12-11T20:00:00", "strDescriptionEN": "Worlds End."}
        card = dict(row, strDescriptionEN="Title Ladder Match\nOtter vs. Badger", strVenue="Target Center",
                    strCity="Minneapolis, MN", strThumb="https://img/card.jpg")
        urls = []

        def lookup(key, eid):
            return sources.sportsdb_event(key, eid, lambda url: urls.append(url) or {"events": [card]})

        fns = {"sportsdb": lambda k, day: [sources._sportsdb_game(row)] if day == "20261211" else [],
               "sportsdb_event": lookup}
        for now in (NOW + H, NOW + 2 * H):
            index.refresh({"thesportsdb_key": "k"}, now=now, sources=fns, sleep=lambda s: None)
            game = next(g for g in index.games(NOW, NOW + D) if g["key"] == "thesportsdb:1234")
            self.assertEqual(game["details"], {"desc": "Title Ladder Match · Otter vs. Badger.\n"
                                                       "At Target Center, Minneapolis, MN.",
                                              "image": "https://img/card.jpg"})
        self.assertEqual([url.split("/")[-1] for url in urls], ["lookupevent.php?id=1234"])

    def test_a_withdrawn_opponent_stays_out_of_both_description_caches(self):
        row = {"idEvent": "1234", "strSport": "Fighting", "strLeague": "AEW", "strEvent": "Worlds End",
               "strTimestamp": "2026-12-11T23:00:00"}
        bout = sources._sportsdb_game(dict(row, strDescriptionEN="World Title Match\nOtter vs. Badger"))
        tbd = sources._sportsdb_game(dict(row, strDescriptionEN="World Title Match\nOtter vs. TBD"))
        sparse = sources._sportsdb_game(row)
        lookup = mock.Mock(return_value=dict(bout, image="https://img/card.jpg"))
        fns = dict(self.fakes.sources(), sportsdb_event=lookup)
        for i, fixture in enumerate((bout, sparse, tbd, sparse), 1):
            self.fakes.sdb["20261211"] = [fixture]
            index.refresh({"thesportsdb_key": "k"}, now=NOW + i * H, sources=fns, sleep=lambda s: None)
            g = next(g for g in index.games(NOW, NOW + D) if g["key"] == "thesportsdb:1234")
            self.assertEqual("Badger" in g["details"]["desc"], i < 3)
            self.assertEqual(g["details"]["image"], "https://img/card.jpg")
        lookup.assert_called_once()

    def test_a_fresh_event_lookup_can_withdraw_a_cached_opponent(self):
        row = {"idEvent": "1234", "strSport": "Fighting", "strLeague": "AEW", "strEvent": "Worlds End",
               "strTimestamp": "2026-12-12T04:00:00"}
        self.fakes.sdb["20261212"] = [sources._sportsdb_game(row)]
        draw = "World Title Match\nOtter vs. "
        lookup = mock.Mock(side_effect=[sources._sportsdb_game(dict(row, strDescriptionEN=draw + name))
                                        for name in ("Badger", "TBD")])
        fns = dict(self.fakes.sources(), sportsdb_event=lookup)
        for i in (1, 7, 8):
            index.refresh({"thesportsdb_key": "k"}, now=NOW + i * H, sources=fns, sleep=lambda s: None)
            g = next(g for g in index.games(NOW, NOW + D) if g["key"] == "thesportsdb:1234")
            self.assertEqual("Badger" in g["details"]["desc"], i == 1)
        self.assertEqual(lookup.call_count, 2)

    def test_an_event_lookup_can_also_withdraw_the_daily_draw(self):
        row = {"idEvent": "1234", "strSport": "Fighting", "strLeague": "AEW", "strEvent": "Worlds End",
               "strTimestamp": "2026-12-12T04:00:00", "strVenue": "Otter Hall"}
        draw = "World Title Match\nOtter vs. "
        bout, tbd, new = [sources._sportsdb_game(dict(row, strDescriptionEN=draw + name))
                          for name in ("Badger", "TBD", "Beaver")]
        lookup = mock.Mock(side_effect=[bout, tbd])
        sparse = sources._sportsdb_game(row)
        for hour, fixture, opponent in ((1, bout, "Badger"), (2, sparse, "Badger"), (7, sparse, ""),
                                        (8, sparse, ""), (9, new, "Beaver")):
            self.fakes.sdb["20261212"] = [fixture]
            fns = self.fakes.sources()
            if hour < 8:    # even the daily cache on its own must have let go of the old opponent
                fns["sportsdb_event"] = lookup
            index.refresh({"thesportsdb_key": "k"}, now=NOW + hour * H, sources=fns, sleep=lambda s: None)
            g, = index.followed([], [], ["thesportsdb:1234"])
            desc = g["details"]["desc"]
            if opponent:
                self.assertIn(opponent, desc)
            else:
                self.assertEqual(desc, "At Otter Hall.")
        self.assertEqual(lookup.call_count, 2)

    def test_card_lookups_are_bounded_and_never_take_another_show(self):
        rows = [dict(SDB, id=str(i), sport="Combat", teams=[], title="Card %d" % i,
                     start=NOW + 2 * H + i) for i in range(16)]
        requests = []

        def lookup(key, eid):
            requests.append(eid)
            return dict(rows[int(eid)], title="Different show", desc="Wrong.", image="https://img/wrong.jpg")

        fns = {"sportsdb": lambda k, day: rows if day == "20261211" else [], "sportsdb_event": lookup}
        for now in (NOW + H, NOW + 2 * H):
            index.refresh({"thesportsdb_key": "k"}, now=now, sources=fns, sleep=lambda s: None)
            for g in index.games(NOW, NOW + D):
                self.assertEqual(g["details"], {"desc": "", "image": ""})
        self.assertEqual(requests, [str(i) for i in range(2 * details.OTHER_LOOKUPS)])

    def test_a_previous_index_still_serves_games_before_the_first_refresh(self):
        import sqlite3
        with sqlite3.connect(index.path()) as db:
            db.execute("ALTER TABLE game DROP COLUMN description")
            db.execute("ALTER TABLE game DROP COLUMN image")
        self.assertEqual([g["key"] for g in index.games(NOW, NOW + D)], ["espn:1", "espn:2"])
        self.assertEqual(index.event_details(), {})
        self.refresh(NOW + H)
        self.assertEqual(index.games(NOW, NOW + D)[0]["key"], "espn:1")

    def test_espn_game_art_is_specific_to_the_meeting_and_a_schedule_photo_wins(self):
        jets = dict(ONE, league="National Hockey League", sport="Hockey", league_id="hockey/nhl",
                    id="401892968", start=NOW + H)
        later = dict(jets, id="401892973", start=NOW + 23 * H)
        raw = {("espn", "nhl", "20261211"): (NOW, [jets, later])}
        first, second = index._build(raw, NOW)["games"]
        self.assertIn("/hockey/nhl/events/401892968.png?", first["details"]["image"])
        self.assertIn("/hockey/nhl/events/401892973.png?", second["details"]["image"])
        self.assertEqual(details.matchup_image(dict(jets, teams=[])), "")
        self.assertEqual(details.matchup_image(dict(jets, league_id="hockey/../../other")), "")
        self.assertEqual(details.matchup_image(dict(jets, source="justwatch")), "")
        raw["thesportsdb", "", "20261211"] = (NOW, [
            dict(jets, source="thesportsdb", id="99", image="https://img/game.jpg")])
        self.assertEqual(index._build(raw, NOW)["games"][0]["details"]["image"], "https://img/game.jpg")

    def test_selected_game_search_uses_both_teams_and_keeps_the_venue_and_preview(self):
        row = dict(PREM, preview="Week 2.")
        found = dict(row, source="thesportsdb", id="72", image="https://img/fixture.jpg", place="The Oval")
        search = mock.Mock(return_value=[dict(found, start=NOW + 9 * H), found])
        cfg = {"thesportsdb_key": "k", "sports": {"guide": [{"kind": "game", "key": "espn:2"}]}}
        fns = {"espn": lambda day: [row] if day == "20261211" else [], "sportsdb_search": search}
        for now in (NOW + H, NOW + 2 * H):
            index.refresh(cfg, now=now, sources=fns, sleep=lambda s: None)
            game = next(g for g in index.games(NOW, NOW + D) if g["key"] == "espn:2")
            self.assertEqual(game["details"], {"desc": "Week 2. At The Oval.", "image": "https://img/fixture.jpg"})
        search.assert_called_once_with("k", "Bournemouth vs Arsenal", "20261211")

    def test_search_respects_league_squad(self):
        women = dict(PREM, league="Women's Premier League")
        self.assertFalse(details._same(dict(PREM, league={"name": "Premier League"}), women, ""))
        self.assertFalse(details._same(PREM, women, PREM["id"]))
        indexed = dict(PREM, league={"name": women["league"]},
                       teams=[dict(t, name=t["name"] + " Women") for t in PREM["teams"]])
        self.assertTrue(details._same(indexed, women, ""))

    def test_merged_lookup_uses_schedule_member(self):
        lookup = mock.Mock(return_value=dict(SDB, desc="First meeting."))
        fns = dict(self.fakes.sources(), sportsdb_event=lookup)
        cfg = {"thesportsdb_key": "k", "sports": {"guide": [{"kind": "game", "key": "espn:1"}]}}
        for i in (1, 2):
            index.refresh(cfg, now=NOW + i * H, sources=fns, sleep=lambda s: None)
            g = index.games(NOW, NOW + D)[0]
            self.assertEqual(g["start"], ONE["start"])
            self.assertEqual(g["details"]["desc"], "First meeting." if i == 1 else "")
            self.fakes.sdb["20261211"] = [dict(SDB, start=SDB["start"] + 60)]
        self.assertEqual(lookup.call_count, 2)

    def test_cached_search_survives_a_missing_stream(self):
        search = mock.Mock(return_value=[dict(PREM, desc="A rematch.")])
        fns = dict(self.fakes.sources(), sportsdb_search=search)
        for i in (1, 2, 3):
            fns["match"] = (lambda *args: {}) if i == 2 else self.fakes.match
            index.refresh({"thesportsdb_key": "k"}, now=NOW + i * H, sources=fns, sleep=lambda s: None)
            self.assertEqual(index.games(NOW, NOW + D)[1]["details"]["desc"], "A rematch.")
        search.assert_called_once()

    def test_cached_details_survive_a_missing_schedule_row_until_the_next_lookup(self):
        show = dict(SDB, sport="Combat", teams=[], title="Worlds End", start=NOW + 10 * H)
        other = dict(show, id="901", title="Another show", image="https://img/show.jpg",
                     desc="Opening round.", place="Otter Hall")
        lookup = mock.Mock(return_value=dict(show, desc="Title match.", image="https://img/card.jpg"))
        fns = dict(self.fakes.sources(), sportsdb_event=lookup)
        for i in (1, 2, 3, 7):
            self.fakes.sdb["20261211"] = [other] if i == 2 else [show, other]
            index.refresh({"thesportsdb_key": "k"}, now=NOW + i * H, sources=fns, sleep=lambda s: None)
            games = {g["key"]: g for g in index.games(NOW, NOW + D)}
            if i == 2:
                self.assertNotIn("thesportsdb:900", games)
            else:
                self.assertEqual(games["thesportsdb:900"]["details"],
                                 {"desc": "Title match.", "image": "https://img/card.jpg"})
            self.assertEqual(lookup.call_count, 2 if i == 7 else 1)

    def test_merged_date_only_session_matches_its_own_lookup(self):
        title = "British Grand Prix Qualifying"
        race = session("espn", "q", title, NOW + 2 * H)
        fixture = dict(session("thesportsdb", "900", title, NOW - 6 * H), timed=False)
        answer = dict(fixture, desc="Qualifying at Silverstone.", image="https://img/race.jpg")
        self.fakes.espn["20261211"] = [race]
        self.fakes.sdb["20261211"] = [fixture]
        lookup = mock.Mock(return_value=answer)
        cfg = {"thesportsdb_key": "k", "sports": {"guide": [{"kind": "game", "key": "espn:q"}]}}
        index.refresh(cfg, now=NOW + H, sources=dict(self.fakes.sources(), sportsdb_event=lookup), sleep=lambda s: None)
        lookup.assert_called_once_with("k", "900")
        g = next(g for g in index.games(NOW, NOW + D) if g["key"] == "espn:q")
        self.assertEqual(g["details"], {"desc": answer["desc"], "image": answer["image"]})
        self.assertFalse(details._same(fixture, dict(answer, start=fixture["start"] + D), "900"))
        self.assertFalse(details._same(dict(fixture, timed=True), answer, "900"))

    def test_whole_boxing_card_survives_refresh_after_five_hours(self):
        start = NOW + 4 * H   # 22:00 UTC, with the main PPV three hours later
        self.fakes.sdb["20261211"] = [dict(SDB, id="901", sport="Combat", teams=[], league="Boxing", league_id="123",
                                           title="Devin Haney vs Liam Paro", start=start)]
        for now in (start, start + 5 * H + 6 * 60, start + 7 * H - 1):
            self.refresh(now)
            self.assertEqual([g["key"] for g in index.games(start, start + H)], ["thesportsdb:901"])
        self.refresh(start + 7 * H + 1)
        self.assertEqual(index.games(start, start + H), [])

    def test_confirmed_card_matches_only_its_original_date(self):
        row = {"idEvent": "1234", "strSport": "Fighting", "strLeague": "AEW", "strEvent": "Worlds End",
               "dateEvent": "2026-12-11", "strCountry": "United States"}
        triller = mock.Mock()
        triller.broadcast.return_value = (NOW + 7 * H, "")
        card, = sources.sportsdb_day("k", "20261211", lambda url: {"events": [row]}, triller)
        extra = dict(sources._sportsdb_game(row), desc="Otter vs. Badger.")
        self.assertFalse(details._same(card, dict(extra, start=extra["start"] + D), "1234"))
        self.assertFalse(details._same(card, dict(extra, title="Other show"), "1234"))
        fns = {"sportsdb": lambda k, day: [card] if day == "20261211" else [],
               "sportsdb_event": lambda k, eid: extra}
        index.refresh({"thesportsdb_key": "k"}, now=NOW + H, sources=fns, sleep=lambda s: None)
        g = next(g for g in index.games(NOW, NOW + D) if g["key"] == "thesportsdb:1234")
        self.assertEqual((g["start"], g["details"]["desc"]), (NOW + 7 * H, "Otter vs. Badger."))

    def test_postponement_removes_the_confirmed_time_and_stored_channel(self):
        from app import config
        from app.sports import channels

        row = {"idEvent": "1234", "strSport": "Fighting", "strLeague": "AEW", "strEvent": "Worlds End",
               "dateEvent": "2026-12-11", "strCountry": "United States"}
        triller = mock.Mock()
        triller.broadcast.return_value = (NOW + 7 * H, "")
        cfg = {"thesportsdb_key": "k", "sports": {"guide": [{"kind": "game", "key": "thesportsdb:1234"}]}}

        def refresh(hour, rows):
            def day(key, date):
                return sources.sportsdb_day(key, date, lambda url: {"events": rows}, triller) if date == "20261211" else []
            now = NOW + hour * H
            index.refresh(cfg, now=now, sources={"sportsdb": day}, sleep=lambda s: None)
            return channels.plan(cfg, now)

        with mock.patch.object(config, "DATA_DIR", self.dir), mock.patch("app.guide.xmltv.refresh_events"):
            self.assertEqual(refresh(1, [row])["6000"]["start"], NOW + 7 * H)
            self.assertEqual(refresh(2, [])["6000"]["start"], NOW + 7 * H)
            self.assertEqual(refresh(3, [dict(row, strPostponed="yes")]), {})
            self.assertEqual(index.followed([], [], ["thesportsdb:1234"]), [])
            triller.broadcast.assert_called_once()
            triller.broadcast.return_value = (NOW + 8 * H, "")
            self.assertEqual(refresh(4, [row])["6000"]["start"], NOW + 8 * H)

    def test_failed_recheck_keeps_a_confirmed_card_on_its_original_local_date(self):
        row = {"idEvent": "1234", "strSport": "Fighting", "strLeague": "AEW", "strEvent": "Worlds End",
               "dateEvent": "2026-12-11", "strCountry": "United States"}
        site = mock.Mock()
        show = (NOW + 7 * H, "https://img/card.jpg")
        moved = (NOW + 8 * H, "https://img/later.jpg")
        site.broadcast.side_effect = [show, TimeoutError(), moved, None]

        def day(key, date):
            return sources.sportsdb_day(key, date, lambda url: {"events": [row]}, site) if date == "20261211" else []

        for i, expected in enumerate((show, show, moved, None)):
            if expected is None:
                row["strEvent"] = "Another show"
            index.refresh({"thesportsdb_key": "k"}, now=NOW + (5.5 + i) * H, sources={"sportsdb": day},
                          sleep=lambda s: None)
            g = next(g for g in index.games(NOW - D, NOW + D) if g["key"] == "thesportsdb:1234")
            self.assertEqual(g["timed"], expected is not None)
            self.assertEqual((g["start"], g["details"]["image"]), expected or (NOW - 6 * H, ""))

    def test_search_skips_different_squads_and_unconfirmed_results(self):
        game = dict(PREM, title="Arsenal vs Bournemouth", league={"name": "Premier League"})
        fixture = dict(PREM, source="thesportsdb", id="99", image="https://img/test.jpg")
        for rows in ([fixture, dict(fixture, id="98")], [dict(fixture, timed=False)],
                     [dict(fixture, teams=[dict(t, name=t["name"] + " Women") for t in fixture["teams"]])],
                     [dict(fixture, sport="Rugby")], [dict(fixture, start=fixture["start"] - H)]):
            fns = {"sportsdb_search": lambda *args: rows}
            self.assertEqual(details._lookup(game, "k", "", game["title"], "20261211", fns), {})

    def test_event_search_reuses_only_a_unique_match_on_the_same_stream_and_name(self):
        from app.guide import eventindex, index as listings
        label = "MAX UK 01: Arsenal vs Bournemouth @ 11 Dec 09:00 PM London"
        rows = [{"stream_id": str(i), "name": label} for i in range(4)]
        self.fakes.espn["20261211"] = [ONE, dict(PREM, preview="Season opener.", image="https://img/game.jpg")]
        hits = [dict(r, provider="P", evidence=i != 1) for i, r in enumerate(rows)]
        self.fakes.match = lambda config, games: {"espn:2": hits, "espn:1": [hits[2]]}
        self.refresh(NOW + H)
        rows[3]["name"] = label.replace("Arsenal", "Everton")  # slot changed after the match
        with mock.patch("app.providers.catalog.load", return_value={"streams": rows}):
            self.assertEqual(eventindex.rebuild({"providers": [{"id": "P"}]},
                                                datetime.datetime.fromtimestamp(NOW, datetime.timezone.utc)), 4)
        with listings.open_reader("events") as reader:
            programs = reader.programs(list(reader.channels()), NOW, NOW + D)
        p = programs["P/0"][0]
        self.assertEqual((p.desc, p.image, p.start), ("Season opener.", "https://img/game.jpg", NOW + 3 * H))
        for i in (1, 2, 3):
            self.assertNotEqual(programs["P/%d" % i][0].desc, p.desc)

    def test_live_refresh_keeps_only_still_proven_guide_streams_for_the_same_fixture(self):
        from app.guide import index as listings
        start = PREM["start"]
        fixture = game("espn", "2", PREM["league"], PREM["league_id"], start,
                       ("Manchester City", "41"), ("Tottenham Hotspur", "42"))
        self.fakes.espn["20261211"] = [ONE, fixture]
        self.fakes.match = index._match_with_guide(match)
        with listings.Writer("xmltv-P", now=start) as writer:
            writer.program("ch", start, start + 2 * H, "Premier League Soccer", "Man City v Spurs", desc="Live.")
            writer.program("short", start, start + 90, "Premier League Soccer", "Man City v Spurs", desc="Live.")
            writer.commit()
        streams = [{"stream_id": n, "tvg_id": "ch", "name": "Sports %s" % n} for n in (7, 8)]
        streams.append({"stream_id": 10, "tvg_id": "short", "name": "Sports 10"})
        real = match.find

        def refresh(at):
            now = datetime.datetime.fromtimestamp(at, datetime.timezone.utc)
            with mock.patch.object(match, "find", lambda *a, **kw: real(*a, now=now, **kw)), \
                    mock.patch.object(match, "_load", return_value={"streams": streams}):
                index.refresh({"providers": [{"id": "P"}]}, now=at, sources=self.fakes.sources(), sleep=lambda s: None)
            live, = index.followed([], [], ["espn:2"])
            self.assertEqual(live["details"]["desc"], "Live.")
            return [s["stream_id"] for s in live["sources"] if s["evidence"]]

        self.assertEqual(refresh(start - 60), [7, 8, 10])
        streams[1]["tvg_id"] = "other"
        streams.append({"stream_id": 9, "tvg_id": "ch", "name": "Sports 9"})
        self.assertEqual(refresh(start + 60), [7, 10])
        self.assertEqual(refresh(start + 120), [7])
        fixture["start"] += 600  # still near the listing, but the old proof belongs to the original kickoff
        self.assertEqual(refresh(start + H), [])

    def test_a_failed_match_reuses_sources_only_for_the_same_fixture(self):
        label = "MAX UK 01: Arsenal vs Bournemouth @ 11 Dec 09:00 PM London"
        row = {"provider": "P", "stream_id": "7", "name": label, "evidence": True}
        self.fakes.match = lambda config, games: {"espn:2": [row]}
        self.refresh(NOW + H)
        self.fakes.match = mock.Mock(side_effect=RuntimeError("unavailable"))
        with self.assertLogs("coax.sports.index", level="ERROR"):
            self.refresh(NOW + 2 * H)
        self.assertIn(("P", "7", label), index.event_details())
        self.assertEqual(index.followed([], [], ["espn:2"])[0]["sources"], [row])
        # Same ID, title and time, but different teams.
        replacement = dict(PREM, teams=CUP["teams"], preview="Replacement.", image="https://img/other.jpg")
        self.fakes.espn["20261211"] = [ONE, replacement]
        with self.assertLogs("coax.sports.index", level="ERROR"):
            self.refresh(NOW + 3 * H)
        changed, = index.followed([], [], ["espn:2"])
        self.assertEqual(changed["details"]["desc"], "Replacement.")
        self.assertNotIn(("P", "7", label), index.event_details())
        self.assertEqual((changed["sources"], changed["badge"]), ([], None))

    def test_a_failed_match_follows_only_declared_league_and_team_key_changes(self):
        cup = game("espn", "50", "Champions League", "soccer/uefa.champions", NOW + 7 * H, ("Arsenal", "21"),
                   ("Ajax", "52"), kind="international", country="")
        self.fakes.espn["20261211"] = [ONE, PREM, cup]
        self.refresh(NOW + H)
        old, = index.followed([], [], ["espn:50"])
        self.assertTrue(old["sources"])

        # ESPN expands the league name and a domestic game files Ajax under its country.
        cup["league"] = "UEFA Champions League"
        self.fakes.espn["20261212"] = [game("espn", "60", "Dutch Eredivisie", "soccer/ned.1", NOW + 26 * H,
                                          ("PSV", "61"), ("Ajax", "52"), country="Netherlands")]
        self.fakes.match = mock.Mock(side_effect=RuntimeError("unavailable"))
        with self.assertLogs("coax.sports.index", level="ERROR"):
            self.refresh(NOW + 2 * H)
        new, = index.followed([], [], ["espn:50"])
        self.assertNotEqual(old["league_key"], new["league_key"])
        self.assertNotEqual(old["teams"][1]["key"], new["teams"][1]["key"])
        self.assertEqual((new["sources"], new["badge"]), (old["sources"], old["badge"]))

        # Same title, teams and time in another competition with no alias.
        cup.update(league="UEFA Europa League", league_id="soccer/uefa.europa")
        with self.assertLogs("coax.sports.index", level="ERROR"):
            self.refresh(NOW + 3 * H)
        other, = index.followed([], [], ["espn:50"])
        self.assertEqual((other["sources"], other["badge"]), ([], None))

    def test_provider_descriptions_and_artwork_follow_proven_games_only(self):
        from app.guide import index as listings
        when = int(time.time()) + 1800
        cfg = {"providers": [{"id": "P", "lines": [{"username": "account", "password": "secretpass"}]}]}
        catalog = {"streams": [{"stream_id": 7, "tvg_id": "ch", "name": "Channel"}]}
        with listings.Writer("xmltv-P", now=when) as writer:
            writer.program("ch", when, when + H, "Arsenal v Bournemouth", desc="A derby.",
                           image="https://img/game.jpg", program_id="EP42")
            writer.program("ch", when, when + H, "UFC 334 Prelims", desc="The early bouts.")
            writer.program("ch", when, when + H, "UFC 334", desc="Fight night.", image="https://host/secretpass/img")
            writer.program("ch", when, when + H, "UFC 335", subtitle="Replay", desc="An old fight.")
            writer.commit()
        team = dict(PREM, key="team", start=when, place="Otter Hall", details={"desc": "At Otter Hall.", "image": ""})
        card = dict(team, key="card", teams=[], title="UFC 334", sport="Combat", details={"desc": "Named bouts."})
        replay = dict(card, key="other", title="UFC 335", details={})
        with mock.patch.object(match, "_load", return_value=catalog):
            found = index._match_with_guide(match)(cfg, [team, card, replay])
        self.assertEqual(team["details"], {"desc": "A derby. At Otter Hall.", "image": "https://img/game.jpg"})
        self.assertEqual(card["details"], {"desc": "Named bouts."})
        self.assertEqual(replay["details"], {})
        self.assertNotIn("EP42", str(found))
        self.assertNotIn("https://", str(found))

    def test_a_side_show_cannot_supply_the_whole_cards_details(self):
        from app.guide import index as listings
        when = int(time.time()) + 1800
        card = dict(PREM, key="card", start=when, title="UFC 334", teams=[], sport="Combat", details={})
        with listings.Writer("xmltv-P", now=when) as writer:
            for i, part in enumerate(("Undercard", "Post-Fight", "Analysis", "Main-Card")):
                writer.program("ch", when + i * 60, when + H, "UFC 334 " + part, desc=part, image="https://img/part.jpg")
            writer.program("ch", when + 600, when + H, "UFC 334", "Preview", desc="A look ahead.")
            writer.commit()
        with mock.patch.object(match, "_load", return_value={"streams": [{"stream_id": 7, "tvg_id": "ch"}]}):
            found = index._match_with_guide(match)({"providers": [{"id": "P"}]}, [card])
        self.assertTrue(found["card"])
        self.assertEqual(card["details"], {})

    def test_a_card_segment_takes_details_only_from_the_same_segment_near_its_start(self):
        from app.guide import index as listings
        when = int(time.time()) + 1800
        prelims = dict(PREM, key="pre", start=when, title="UFC 335: Prelims", teams=[], sport="Combat", details={})
        main = dict(prelims, key="main", start=when + 2 * H, title="UFC 335: Main Card", details={})
        late = dict(prelims, key="later", start=when + H, title="UFC 335: Multiview", details={})
        with listings.Writer("xmltv-P", now=when) as writer:
            writer.program("ch", when, when + H, "UFC 335: Early Prelims", desc="Early bouts.")
            writer.program("ch", when + 60, when + H, "UFC 335: Prelims", desc="Preliminary bouts.",
                           image="https://img/pre.jpg")
            writer.program("ch", when + 2 * H, when + 3 * H, "UFC 335: Oliveira vs Lopes", desc="Title fight.")
            writer.program("ch", when + 2 * H, when + 3 * H, "UFC 335", "Main Card", desc="Main bouts.",
                           image="https://img/main.jpg")
            writer.program("ch", when + 2 * H, when + 3 * H, "UFC 335: Multiview", desc="Later views.")
            writer.commit()
        with mock.patch.object(match, "_load", return_value={"streams": [{"stream_id": 7, "tvg_id": "ch"}]}):
            index._match_with_guide(match)({"providers": [{"id": "P"}]}, [prelims, main, late])
        self.assertEqual(prelims["details"], {"desc": "Preliminary bouts.", "image": "https://img/pre.jpg"})
        self.assertEqual(main["details"], {"desc": "Main bouts.", "image": "https://img/main.jpg"})
        self.assertEqual(late["details"], {})

    def test_failed_or_partial_source_keeps_rows(self):
        self.fakes.espn = {"20261211": [PREM]}      # League One's scoreboard did not answer
        self.fakes.sdb = None
        self.refresh(NOW + H)
        self.assertEqual([g["key"] for g in index.games(NOW, NOW + 3 * D)], ["espn:1", "espn:2", "espn:3"])
        self.fakes.espn = None
        self.refresh(NOW + 2 * H)
        self.assertEqual(len(index.games(NOW, NOW + 3 * D)), 3)
        self.assertEqual(index.status()["sources"]["espn"], "not answered")
        self.assertEqual(index.status()["refreshed_at"], NOW + 2 * H)

    def test_tree_counts(self):
        tree = index.tree()
        self.assertEqual([(s["sport"], s["games"]) for s in tree], [(SOCCER, 3)])
        self.assertEqual([(c["country"], c["games"]) for c in tree[0]["countries"]], [("England", 3)])
        self.assertEqual([(l["name"], l["kind"], l["games"]) for l in tree[0]["countries"][0]["leagues"]],
                         [("English FA Cup", "cup", 1), ("English League One", "league", 1),
                          ("English Premier League", "league", 1)])
        lg = index.league("unamerican-football/england/english-league-one")
        self.assertEqual([(t["name"], t["games"]) for t in lg["teams"]], [("Leyton Orient", 1), ("Wrexham", 1)])
        self.assertIsNone(index.league("nope"))

    def test_search_carries_crests(self):
        found = index.search("wrex")
        self.assertEqual([(t["name"], t["logo"]) for t in found["teams"]], [("Wrexham", "w.png")])
        self.assertEqual([(l["name"], l["logo"]) for l in index.search("league one")["leagues"]],
                         [("English League One", "")])     # no league has a logo yet: initials

    def test_search_matches_words_and_names_countries(self):
        self.assertEqual(index.search("ourne")["teams"], [])        # never inside a word (Bournemouth)
        self.assertEqual([t["name"] for t in index.search("bourne")["teams"]], ["Bournemouth"])   # a word's start
        for text in ("England", "uk", "ENGLISH"):                    # a country, a short form, its adjective
            found = index.search(text)
            self.assertIn("England", found["countries"])
            self.assertEqual(len(found["leagues"]), 3, text)
            self.assertIn("Wrexham", [t["name"] for t in found["teams"]], text)
        self.assertEqual(index.countries_named("US"), ("United States",))
        self.assertEqual(index.countries_named("España"), ("Spain",))
        self.assertEqual(index.search("us"), {"leagues": [], "teams": [], "countries": ["United States"]})

    def test_leagues_in_their_off_season_are_known(self):
        known = [{"sport": "basketball", "slug": "wnba", "id": "59", "name": "WNBA", "abbreviation": "WNBA",
                  "country": "United States", "kind": "league"},
                 {"sport": "soccer", "slug": "eng.1", "id": "23", "name": "English Premier League",
                  "abbreviation": "EPL", "country": "England", "kind": "league"},
                 {"sport": "field-hockey", "slug": "x", "id": "1", "name": "No Label", "country": "", "kind": "league"}]
        index.refresh({"thesportsdb_key": "k"}, now=NOW, sleep=lambda s: None,
                      sources=dict(self.fakes.sources(), espn_leagues=lambda: known))
        wnba = "basketball/united-states/wnba"
        self.assertTrue(index.exists("league", wnba))
        self.assertEqual(index.league(wnba)["games"], [])
        self.assertEqual(index.league(wnba)["league"]["country"], "United States")
        # a league with games is that one league, not a second copy; a sport with no label is left out
        self.assertEqual(index._read(lambda con: con.execute(
            "SELECT key FROM league WHERE name = 'English Premier League'").fetchall()),
            [("unamerican-football/england/english-premier-league",)])
        self.assertEqual([x["sport"] for x in index.tree()], [SOCCER])     # no games: not in the tree
        self.assertFalse(index.exists("league", "basketball/intl/no-label"))

    def test_sources_and_badge(self):
        by_key = {g["key"]: g for g in index.games(NOW, NOW + 3 * D)}
        self.assertEqual(by_key["espn:2"]["badge"], "iptv")
        self.assertEqual(by_key["espn:2"]["sources"][0]["provider"], "P")
        self.assertIsNone(by_key["espn:1"]["badge"])
        self.assertEqual(by_key["espn:1"]["sources"], [])

    def test_same_team_id_in_another_sport_is_another_team(self):
        nfl = dict(game("espn", "7", "NFL", "football/nfl", NOW + 4 * H, ("Bears", "11"), ("Packers", "12"),
                        country="United States"), sport="American Football")
        self.fakes.espn["20261211"] = [ONE, PREM, nfl]
        self.refresh(NOW + H)
        teams = [t["key"] for t in index.games(NOW + 4 * H, NOW + 4 * H + 1)[0]["teams"]]
        self.assertEqual(teams, ["american-football/united-states/bears", "american-football/united-states/packers"])
        self.assertEqual(index.team("unamerican-football/england/wrexham")["team"]["name"], "Wrexham")

    def test_national_leagues_are_not_international(self):
        # an ESPN answer kept from before the slug table (country "", international), and a league only JustWatch has
        mls = game("espn", "40", "MLS", "soccer/usa.1", NOW + 6 * H, ("Austin FC", "41"), ("LAFC", "42"),
                   kind="international", country="")
        ucl = game("espn", "50", "UEFA Champions League", "soccer/uefa.champions", NOW + 7 * H, ("Inter", "51"),
                   ("Ajax", "52"), kind="international", country="")
        kl = game("justwatch", "jw-60", "K-League 1", "scn-foo-1", NOW + 8 * H, ("Ulsan HD", ""), ("Jeonbuk", ""),
                  country="")
        self.fakes.espn["20261211"] = [ONE, PREM, mls, ucl]
        self.refresh(NOW + H)
        index.refresh({}, now=NOW + H, sleep=lambda s: None,
                      sources={"justwatch": lambda c, d: [kl] if d == "20261211" else [],
                               "justwatch_countries": lambda: ["US"]})
        where = {l["name"]: (c["country"], l["kind"]) for c in index.tree()[0]["countries"] for l in c["leagues"]}
        self.assertEqual(where["MLS"], ("United States", "league"))
        self.assertEqual(where["K-League 1"], ("South Korea", "league"))
        self.assertEqual(where["UEFA Champions League"], ("International", "international"))

    def test_a_league_without_a_country_takes_the_one_its_name_says(self):
        def g(gid, sport, league, kind="league", source="espn"):
            return dict(game(source, gid, league, "", NOW + 6 * H, ("Side A " + gid, ""), ("Side B " + gid, ""),
                             kind=kind, country=""), sport=sport)
        self.fakes.espn["20261211"] = [
            g("c1", "Cricket", "Big Bash League"), g("c2", "Cricket", "International League T20", "international"),
            g("c3", "Cricket", "New Zealand Cricket Women's One Day Competition"),
            g("c4", "Cricket", "India Women tour of South Africa 2026/27", "international"),
            g("c5", "Cricket", "Logan Cup", "cup"), g("r1", "Rugby Union", "Japan Rugby League One"),
            g("r2", "Rugby Union", "Indian Premier League")]      # the cricket table is cricket's
        self.refresh(NOW + H)
        rows = {lg["name"]: (c["country"], lg["kind"]) for s in index.tree() for c in s["countries"]
                for lg in c["leagues"] if s["sport"] != SOCCER}
        self.assertEqual(rows, {
            "Big Bash League": ("Australia", "league"), "International League T20": ("United Arab Emirates", "league"),
            "New Zealand Cricket Women's One Day Competition": ("New Zealand", "league"),
            "India Women tour of South Africa 2026/27": ("International", "international"),
            "Logan Cup": ("Zimbabwe", "cup"), "Japan Rugby League One": ("Japan", "league"),
            "Indian Premier League": ("India", "league")})
        # a follow saved while the league sat under International finds it
        self.assertEqual(index.canonical("league", ["cricket/intl/big-bash-league", "cricket/intl/logan-cup"]),
                         {"cricket/intl/big-bash-league": "cricket/australia/big-bash-league",
                          "cricket/intl/logan-cup": "cricket/zimbabwe/logan-cup"})

    def test_a_second_schedule_cannot_revive_the_same_game_without_its_details(self):
        nhl = dict(ONE, sport="Hockey", league="National Hockey League", league_id="hockey/nhl",
                   country="United States", start=NOW, final=True, place="Otter Arena")
        other = dict(nhl, source="justwatch", id="9", country="", teams=list(reversed(nhl["teams"])), final=False, place="")
        raw = {("espn", "", "20261211"): (NOW, [nhl]), ("justwatch", "US", "20261211"): (NOW, [other])}
        (g,) = index._build(raw, NOW + 3.5 * H)["games"]
        self.assertEqual((g["key"], g["final"], g["details"]["desc"]), ("espn:1", True, "At Otter Arena."))
        self.assertEqual(index._build(raw, NOW + 4 * H + 1)["games"], [])
        other["start"] += 15 * 60
        (g,) = index._build(raw, NOW + 4 * H + 6 * 60)["games"]
        self.assertEqual((g["key"], g["final"], g["details"]["desc"]), ("espn:1", True, "At Otter Arena."))
        self.assertEqual(index._build(raw, other["start"] + 4 * H + 1)["games"], [])
        other["teams"] = PREM["teams"]
        self.assertEqual([g["key"] for g in index._build(raw, NOW + 3.5 * H)["games"]], ["justwatch:9"])

    def test_a_second_schedule_cannot_revive_a_finished_fight_card(self):
        from app.sports import guide as sports

        card = dict(ONE, id="44", sport="Combat", teams=[], title="UFC 334", league="UFC", league_id="mma/ufc",
                    start=NOW, final=True)
        other = dict(card, source="thesportsdb", id="900", league_id="123", final=False)
        self.fakes.espn["20261211"] = [card]
        self.fakes.sdb["20261211"] = [other]
        for elapsed in (2.5, 3.5, 5.5):
            if elapsed == 5.5:
                card["stop"] = NOW + 3 * H
            now = NOW + elapsed * H
            self.refresh(now)
            games = [g for g in index.games(NOW, NOW + H) if g["sport"] == "Combat"]
            self.assertEqual([(g["key"], g["final"]) for g in games], [("espn:44", True)])
            cfg = {"sports": {"guide": [{"kind": "league", "key": games[0]["league_key"]}]}}
            self.assertEqual(bool(sports.chosen(games, cfg, now)), elapsed < 3)
        self.refresh(NOW + 7 * H + 1)
        self.assertEqual(index.games(NOW, NOW + H), [])

    def test_a_late_final_keeps_the_stored_card_from_returning(self):
        from app import config
        from app.sports import channels

        card = dict(ONE, id="44", sport="Combat", teams=[], title="UFC 334", league="UFC", league_id="mma/ufc", start=NOW)
        self.fakes.espn["20261211"] = [card]
        cfg = {"sports": {"guide": [{"kind": "game", "key": "espn:44"}]}}
        with mock.patch.object(config, "DATA_DIR", self.dir), mock.patch("app.guide.xmltv.refresh_events"):
            self.refresh(NOW + H)
            self.assertEqual(channels.plan(cfg, NOW + H)["6000"]["end"], NOW + 7 * H)
            card["final"] = True
            now = NOW + 4 * H
            self.refresh(now)
            self.assertEqual(index.games(NOW, NOW + H), [])
            self.assertEqual(channels.plan(cfg, now), {})

    def test_an_earlier_schedule_stop_supersedes_a_stored_guide_stop_and_an_open_copy(self):
        from app import config
        from app.sports import channels

        fight = dict(ONE, id="44", sport="Combat", teams=[], title="UFC 334", league="UFC", league_id="mma/ufc",
                     start=NOW)
        self.fakes.espn["20261211"] = [fight]
        self.fakes.sdb["20261211"] = [dict(fight, source="thesportsdb", id="900", league_id="123")]
        cfg = {"sports": {"guide": [{"kind": "game", "key": "espn:44"}]}}

        def matched(config, games):
            for g in games:
                if g["sport"] == "Combat" and not g["stop"]:
                    g["guide_stop"] = NOW + 12 * H
            return {}

        self.fakes.match = matched
        with mock.patch.object(config, "DATA_DIR", self.dir), mock.patch("app.guide.xmltv.refresh_events"):
            self.refresh(NOW + H)
            self.assertEqual(channels.plan(cfg, NOW + H)["6000"]["end"], NOW + 12 * H)
            fight["stop"] = NOW + 2 * H
            for now in (NOW + 8 * H, NOW + 9 * H):
                self.refresh(now)
                self.assertEqual(channels.plan(cfg, now), {})

    def test_final_is_carried_and_a_long_game_stays_until_its_expected_end(self):
        nfl = dict(game("espn", "7", "NFL", "football/nfl", NOW + H, ("Bears", "11"), ("Packers", "12"),
                        country="United States"), sport="American Football")
        self.fakes.espn["20261211"] = [ONE, dict(PREM, final=True), nfl]
        self.refresh(NOW + H)
        self.assertEqual({g["key"]: g["final"] for g in index.games(NOW, NOW + D)},
                         {"espn:1": False, "espn:2": True, "espn:7": False})
        raw = {("espn", "", "20261211"): (NOW, [nfl, dict(PREM, final=True)])}

        def listed(after):
            return [g["key"] for g in index._build(raw, NOW + after * H)["games"]]
        # the NFL game (from NOW + 1 h): 3.5 h and the overtime, so "final" is still read; the football game
        # (from NOW + 3 h, final): 3 h after its start, as before
        self.assertEqual(listed(5.5), ["espn:7", "espn:2"])
        self.assertEqual(listed(5.6), ["espn:2"])
        self.assertEqual(listed(6), ["espn:2"])
        self.assertEqual(listed(6.1), [])

    def test_a_late_game_stays_listed_past_eastern_midnight(self):
        late = dict(game("espn", "8", "NFL", "football/nfl", NOW + 9 * H, ("Bears", "11"), ("Packers", "12"),
                         country="United States"), sport="American Football")    # 22:00 Eastern on Dec 11
        self.fakes.espn["20261211"] = [ONE, PREM, late]
        self.refresh(NOW + H)
        self.refresh(NOW + 11.5 * H)        # 00:30 Eastern on Dec 12: Dec 11 is no longer read
        self.assertIn("espn:8", [g["key"] for g in index.games(NOW + 8 * H, NOW + 12 * H)])

    def test_a_team_followed_from_a_cup_keeps_its_games_once_it_has_a_country(self):
        from app.sports import guide as sguide
        ucl = game("espn", "50", "UEFA Champions League", "soccer/uefa.champions", NOW + 7 * H, ("Inter", "51"),
                   ("Ajax", "52"), kind="international", country="")
        self.fakes.espn = {"20261211": [ucl]}
        self.refresh(NOW + H)
        [ajax] = [t["key"] for g in index.games(NOW, NOW + D) for t in g["teams"] if t["name"] == "Ajax"]
        self.assertEqual(ajax, "unamerican-football/intl/ajax")
        follow = {"sports": {"guide": [{"kind": "team", "key": ajax}]}}
        # a league game of Ajax comes into the window: the club is filed under its country from now on
        ere = game("espn", "60", "Dutch Eredivisie", "soccer/ned.1", NOW + 26 * H, ("PSV", "61"), ("Ajax", "52"),
                   country="Netherlands")
        self.fakes.espn = {"20261211": [ucl], "20261212": [ere]}
        self.refresh(NOW + 2 * H)
        leagues, teams = sguide.follows(follow)
        self.assertEqual(sorted(g["key"] for g in index.followed(leagues, teams)), ["espn:50", "espn:60"])
        self.assertEqual(index.canonical("team", [ajax]), {ajax: "unamerican-football/netherlands/ajax"})

    def test_a_merged_league_key_leads_to_its_league_after_the_shared_game_is_over(self):
        later = game("espn", "9", "English League One", "soccer/eng.3", NOW + 2 * D, ("Wrexham", "12"),
                     ("Leyton Orient", "11"))
        self.fakes.espn = {"20261211": [ONE, PREM], "20261213": [CUP, later]}
        self.fakes.sdb = {"20261211": [dict(SDB, league="EFL League One")]}
        self.refresh(NOW + H)
        old, new = "unamerican-football/england/efl-league-one", "unamerican-football/england/english-league-one"
        self.assertEqual(index.canonical("league", [old]), {old: new})
        self.refresh(NOW + 8 * H)       # the one game the two sources shared is over
        self.assertEqual(index.canonical("league", [old]), {old: new})
        self.assertEqual(index.canonical("league", [new]), {})

    def test_womens_league_club_is_another_team(self):
        # ESPN names a WSL club like the men's ("Chelsea"); JustWatch says "Chelsea FC" in "Super League Women"
        wsl = game("espn", "8", "English Women's Super League", "soccer/eng.w.1", NOW + 5 * H,
                   ("London City Lionesses", "81"), ("Chelsea", "82"))
        jw = dict(game("justwatch", "se-8", "Super League Women", "", NOW + 5 * H, ("London City Lionesses", ""),
                       ("Chelsea FC", "")), country="")
        self.fakes.espn["20261211"] = [ONE, PREM, wsl]
        self.refresh(NOW + H)
        index.refresh({}, now=NOW + H, sleep=lambda s: None,
                      sources={"justwatch": lambda c, d: [jw] if d == "20261211" else [],
                               "justwatch_countries": lambda: ["US"]})
        found = index.games(NOW + 5 * H, NOW + 5 * H + 1)
        self.assertEqual(len(found), 1)
        self.assertEqual([t["name"] for t in found[0]["teams"]], ["London City Lionesses", "Chelsea Women"])
        self.assertEqual([g["key"] for g in index.team("unamerican-football/england/chelsea")["games"]], ["espn:3"])

    def test_justwatch_countries_merge(self):
        jw = dict(game("justwatch", "se-1", "English Premier League", "", NOW + 3 * H, ("Arsenal", ""),
                       ("Bournemouth", "")), country="")
        offers = {"GB": [{"country": "GB", "name": "Sky Go", "kind": "streaming"}],
                  "ES": [{"country": "ES", "name": "DAZN", "kind": "streaming"}]}
        fakes = self.fakes.sources()
        fakes["justwatch_countries"] = lambda: ["GB", "ES"]
        fakes["justwatch"] = lambda c, day: [dict(jw, broadcasts=offers[c])] if day == "20261211" else []
        index.refresh({}, now=NOW + H, sources=fakes, sleep=lambda s: None)
        prem = [g for g in index.games(NOW, NOW + D) if "Arsenal" in g["title"]]
        self.assertEqual([g["key"] for g in prem], ["espn:2"])
        self.assertEqual({(b["country"], b["name"]) for b in prem[0]["broadcasts"] if b["source"] == "justwatch"},
                         {("GB", "Sky Go"), ("ES", "DAZN")})
        self.assertEqual(index.status()["sources"]["thesportsdb"], "off")

    def test_a_game_espn_cancels_leaves_the_index_even_with_no_game_left_that_day(self):
        days = {"20261213": [CUP]}
        fakes = {"espn": lambda day: days.get(day, [])}
        index.refresh({}, now=NOW, sources=fakes, sleep=lambda s: None)
        self.assertIn("espn:3", [g["key"] for g in index.games(NOW, NOW + 3 * D)])
        days["20261213"] = [{"gone": True, "id": "3"}]
        index.refresh({}, now=NOW + 6 * H + 60, sources=fakes, sleep=lambda s: None)
        self.assertNotIn("espn:3", [g["key"] for g in index.games(NOW, NOW + 3 * D)])
        # a day ESPN did not answer keeps what it had
        days["20261213"] = [CUP]
        index.refresh({}, now=NOW + 12 * H + 120, sources=fakes, sleep=lambda s: None)
        fakes["espn"] = lambda day: None
        index.refresh({}, now=NOW + 18 * H + 180, sources=fakes, sleep=lambda s: None)
        self.assertIn("espn:3", [g["key"] for g in index.games(NOW, NOW + 3 * D)])

    def test_an_evening_refresh_still_reads_cards_that_started_before_midnight_utc(self):
        now = NOW + 6 * H  # midnight UTC, still Friday in New York
        show = dict(SDB, id="1", league="Boxing", league_id="boxing", sport="Combat", title="A vs B",
                    start=now - H, teams=[], desc="Title fight.")
        calls = []

        def fetch(key, day):
            calls.append(day)
            return [show] if day == "20261211" else []

        index.refresh({"thesportsdb_key": "k"}, now=now, sources={
            "sportsdb": fetch,
            "sportsdb_tv": lambda k, day: {"1": [{"name": "Fight TV"}]} if day == "20261211" else {},
        }, sleep=lambda s: None)
        self.assertEqual(index.games(now - H, now)[0]["broadcasts"][0]["name"], "Fight TV")
        self.assertEqual(calls.count("20261211"), 1)
        self.assertIn("20261225", calls)
        self.assertEqual(index.games(now - H, now)[0]["details"]["desc"], "Title fight.")

    def test_main_card_survives_late_refresh_and_match_failure(self):
        from app import config
        from app.sports import channels

        start = NOW + 8 * D + 4 * H   # Dec 19, 22:00 UTC
        fight = dict(SDB, league="Boxing", league_id="boxing", sport="Combat", title="Devin Haney vs Liam Paro",
                     start=start, teams=[])
        feed = {"stream_id": 31, "name": "DAZN US 31: Haney vs. Paro @ 19 Dec 08:00 PM ET"}
        cfg = {"thesportsdb_key": "k", "providers": [{"id": "P"}]}
        fns = {"sportsdb": lambda k, day: [fight] if day == "20261219" else [],
               "match": index._match_with_guide(match)}

        def refresh(at):
            now = datetime.datetime.fromtimestamp(at, datetime.timezone.utc)
            real = match.find
            with mock.patch.object(match, "find", lambda *a, **kw: real(*a, now=now, **kw)), \
                    mock.patch.object(match, "_load", return_value={"streams": [feed]}):
                index.refresh(cfg, now=at, sources=fns, sleep=lambda s: None)
            return index.followed([], [], ["thesportsdb:900"])

        game, = refresh(start - H)
        self.assertEqual((game["start"], game["main_start"]), (start, start + 3 * H))
        self.assertEqual(index.games(start, start + H)[0]["main_start"], start + 3 * H)
        cfg["sports"] = {"guide": [{"kind": "game", "key": game["key"]}]}
        with mock.patch.object(config, "DATA_DIR", self.dir), mock.patch("app.guide.xmltv.refresh_events"):
            saved = channels.plan(cfg, start)["6000"]
        self.assertEqual(saved["parts"][0]["main_start"], start + 3 * H)
        self.assertEqual(saved["streams"], [{"provider": "P", "stream_id": "31"}])
        feed["name"] = "DAZN US 31: Haney vs. Paro (Main Card) @ 19 Dec 09:00 PM ET"
        self.assertEqual(refresh(start)[0]["main_start"], start + 4 * H)
        feed["name"] = "DAZN US 31: Haney vs. Paro @ 19 Dec 08:00 PM ET"
        self.assertEqual(refresh(start + H)[0]["main_start"], start + 4 * H)
        fns["match"] = mock.Mock(side_effect=RuntimeError("unavailable"))
        with self.assertLogs("coax.sports.index", level="ERROR"):
            live, = refresh(start + 7.5 * H)
        self.assertEqual(live["main_start"], start + 4 * H)
        del fns["match"]
        self.assertEqual(refresh(start + 8 * H + 1), [])

    def test_provider_stops_survive_refresh_and_supersede_estimates_for_main_and_whole_cards(self):
        from app import config
        from app.guide import index as listings
        from app.sports import channels

        start = NOW + 2 * H
        fight = dict(SDB, league="UFC", league_id="ufc", sport="Combat", title="UFC 334",
                     start=start, teams=[], broadcasts=[{"name": "DAZN", "country": "US"}])
        main = dict(fight, id="901", title="UFC 335: Main Card")
        cfg = {"thesportsdb_key": "k", "providers": [{"id": "P"}],
               "sports": {"guide": [{"kind": "game", "key": "thesportsdb:900"}]}}
        schedule = mock.Mock(return_value=(start + H, start + 5 * H))
        fns = {"sportsdb": lambda k, day: [fight, main] if day == "20261211" else [],
               "match": index._match_with_guide(match), "dazn": schedule}
        real = match.find

        def refresh(at):
            now = datetime.datetime.fromtimestamp(at, datetime.timezone.utc)
            with mock.patch.object(match, "find", lambda *a, **kw: real(*a, now=now, **kw)), \
                    mock.patch.object(match, "_load", return_value={"streams": [
                        {"stream_id": 7, "name": "Sports", "tvg_id": "ch"},
                        {"stream_id": 8, "name": "Sports 2", "tvg_id": "main"}]}):
                index.refresh(cfg, now=at, sources=fns, sleep=lambda s: None)
            return index.followed([], [], ["thesportsdb:900", "thesportsdb:901"])

        def guide_stops(stop):
            with listings.Writer("xmltv-P", now=start) as writer:
                writer.program("ch", start + 2 * H, stop, "UFC 334", "Main Card")
                writer.program("main", start, start + 13 * H, "UFC 335: Main Card")
                writer.commit()

        guide_stops(start + 14 * H)
        whole, dedicated = refresh(start - H)
        self.assertEqual((whole["start"], whole["guide_stop"]), (start, start + 14 * H))
        self.assertEqual(dedicated["guide_stop"], start + 13 * H)
        info = index.event_details()
        self.assertEqual(info[("P", "7", "Sports")][5:], ((start + 6 * H, True), start + 14 * H))
        self.assertEqual(info[("P", "8", "Sports 2")][5:], (None, start + 13 * H))
        schedule.assert_not_called()
        with mock.patch.object(config, "DATA_DIR", self.dir), mock.patch("app.guide.xmltv.refresh_events"):
            self.assertEqual(channels.plan(cfg, start)["6000"]["end"], start + 14 * H)
            fns["match"] = mock.Mock(side_effect=RuntimeError("unavailable"))
            with self.assertLogs("coax.sports.index", level="ERROR"):
                self.assertEqual([g["guide_stop"] for g in refresh(start + 12 * H)], [start + 14 * H, start + 13 * H])
            self.assertEqual(index.event_details()[("P", "7", "Sports")][6], start + 14 * H)
            fns["match"] = index._match_with_guide(match)
            guide_stops(start + 12 * H + 30)
            self.assertEqual(refresh(start + 12 * H + 60)[0]["key"], dedicated["key"])
            self.assertEqual(channels.plan(cfg, start + 12 * H + 60), {})

    def test_shorter_stop_does_not_reopen_after_a_missing_guide_or_follow_a_reused_id(self):
        start = NOW + H
        fight = dict(SDB, league="UFC", league_id="ufc", sport="Combat", title="UFC 334", start=start, teams=[])
        self.fakes.sdb = {"20261211": [fight]}
        row = {"provider": "P", "stream_id": "7", "name": "UFC 334 @ 11 Dec 02:00 PM ET", "evidence": True}
        key = ("P", "7", row["name"])

        def matched(config, games):
            for g in games:
                if g["sport"] == "Combat":
                    g["guide_stop"] = start + H
            return {"thesportsdb:900": [row, dict(row, stream_id="8", evidence=False)]}

        self.fakes.match = matched
        self.refresh(start)
        self.fakes.match = lambda *args: {}
        for at in (start + H + 1, start + 2 * H):
            self.refresh(at)
            self.assertEqual(index.followed([], [], ["thesportsdb:900"]), [])
            details = index.event_details()
            self.assertEqual(list(details), [key])
            self.assertEqual(details[key][6], start + H)
            self.assertNotIn(("P", "7", "UFC 335 @ 11 Dec 05:00 PM ET"), details)
        self.fakes.match = lambda *args: {"espn:2": [row]}
        self.refresh(start + 2 * H + 60)
        self.assertIsNone(index.event_details()[key])  # a second claimant, never a stale stop
        fight["title"] = "UFC 335"
        self.fakes.match = lambda *args: {}
        self.refresh(start + 3 * H)
        replacement, = index.followed([], [], ["thesportsdb:900"])
        self.assertNotIn("guide_stop", replacement)
        self.assertNotIn(key, index.event_details())

    def test_final_keeps_the_short_broadcast_stop_only_until_the_guide_estimate(self):
        from app import config
        from app.guide import eventindex, index as listings
        from app.sports import channels

        start, main, stop, fallback = (NOW + h * H for h in (1, 3, 5, 7))
        fight = dict(SDB, league="UFC", league_id="ufc", sport="Combat", title="UFC 334", start=start, teams=[])
        moved = dict(fight, id="901", title="UFC 335")
        self.fakes.sdb = {"20261211": [fight, moved]}
        row = {"provider": "P", "stream_id": "7", "name": "PPV US 07: UFC 334 (Main Card) @ 11 Dec 04:00 PM ET",
               "evidence": True}
        other = dict(row, stream_id="8", name="PPV US 08: UFC 335 (Main Card) @ 11 Dec 04:00 PM ET")
        key = ("P", "7", row["name"])
        cfg = {"providers": [{"id": "P"}], "sports": {"guide": [{"kind": "game", "key": "thesportsdb:900"}]}}

        def matched(config, games):
            for g in games:
                if g["sport"] == "Combat":
                    g.update(main_start=main, guide_stop=stop)
            return {"thesportsdb:900": [row], "thesportsdb:901": [other]}

        with mock.patch.object(config, "DATA_DIR", self.dir), mock.patch("app.guide.xmltv.refresh_events"):
            self.fakes.match = matched
            self.refresh(start)
            self.assertEqual(index.event_details()[key][5:], ((fallback, True), stop))
            self.assertEqual(index.event_details()[("P", "8", other["name"])][6], stop)
            self.assertEqual(channels.plan(cfg, start)["6000"]["end"], stop)
            fight.update(final=True, stop=stop)
            moved.update(final=True, stop=stop, start=start + H // 2)  # different fixture with the same ID
            self.fakes.match = lambda *args: {"thesportsdb:900": [row]}
            self.refresh(stop)
            self.assertEqual(index.event_details()[key][6], stop)
            self.fakes.match = lambda *args: {}
            for at in (stop + H // 2, stop + H):
                self.refresh(at)
                self.assertEqual(index.followed([], [], ["thesportsdb:900"]), [])
                self.assertEqual(channels.plan(cfg, at), {})
            with mock.patch("app.providers.catalog.load", return_value={"streams": [row, other]}):
                eventindex.rebuild(cfg, datetime.datetime.fromtimestamp(at, datetime.timezone.utc))
            with listings.open_reader("events") as reader:
                shows = reader.programs(["P/7", "P/8"], at, fallback)
                self.assertTrue(shows.get("P/8"))
                self.assertFalse(shows.get("P/7"))
            self.assertEqual(index.event_details()[key][6], stop)
            self.refresh(fallback)
            self.assertNotIn(key, index.event_details())

    def test_new_schedule_with_same_id_discards_main_time(self):
        fight = dict(SDB, league="Boxing", league_id="boxing", sport="Combat", title="Devin Haney vs Liam Paro",
                     start=NOW + 4 * H, teams=[])
        self.fakes.sdb = {"20261211": [fight]}

        def matched(config, games):
            for g in games:
                if g["sport"] == "Combat":
                    g["main_start"] = g["start"] + 3 * H
            return {}

        self.fakes.match = matched
        self.refresh(NOW + H)
        self.assertEqual(index.followed([], [], ["thesportsdb:900"])[0]["main_start"], NOW + 7 * H)
        self.fakes.match = lambda *args: {}
        self.refresh(NOW + 2 * H)
        self.assertEqual(index.followed([], [], ["thesportsdb:900"])[0]["main_start"], NOW + 7 * H)
        fight["start"] += H
        self.refresh(NOW + 3 * H)
        self.assertNotIn("main_start", index.followed([], [], ["thesportsdb:900"])[0])

    def test_dazn_corrections_follow_only_the_same_card_and_yield_to_the_provider_guide(self):
        from app.sports import guide as sports

        start = NOW + 4 * H
        fight = dict(SDB, league="Boxing", league_id="boxing", sport="Combat", title="Devin Haney vs Liam Paro",
                     start=start, teams=[], broadcasts=[{"name": "DAZN", "country": "United States"}])
        self.fakes.sdb = {"20261211": [fight]}
        lookup = mock.Mock(return_value=(start + 2 * H, None))
        fns = dict(self.fakes.sources(), dazn=lookup)

        def refresh(at):
            index.refresh({"thesportsdb_key": "k"}, now=at, sources=fns, sleep=lambda s: None)
            return index.followed([], [], ["thesportsdb:900"])[0]

        game = refresh(NOW + H)
        self.assertEqual((game["start"], game["main_start"], sports.end(game)), (start, start + 2 * H, start + 6 * H))
        self.assertNotIn("guide_stop", game)
        lookup.return_value = (start + 3 * H, start + 8 * H)
        self.assertEqual(refresh(NOW + 2 * H)["guide_stop"], start + 8 * H)
        lookup.return_value = (start + 3 * H, start + 5 * H)
        self.assertEqual(refresh(NOW + 3 * H)["guide_stop"], start + 5 * H)
        lookup.side_effect = OSError("unavailable")
        with self.assertLogs("coax.sports.index", level="WARNING"):
            self.assertEqual(refresh(start)["guide_stop"], start + 5 * H)

        def provider(config, games):
            for g in games:
                if g["sport"] == "Combat":
                    g["guide_stop"] = start + 6 * H
            return {}
        fns["match"] = provider
        lookup.reset_mock(side_effect=True)
        self.assertEqual(refresh(start + H)["guide_stop"], start + 6 * H)
        lookup.assert_not_called()
        fns["match"] = lambda *args: {}
        self.assertEqual(refresh(start + 2 * H)["guide_stop"], start + 6 * H)
        fight.update(title="Replacement", broadcasts=[])
        self.assertNotIn("guide_stop", refresh(start + 3 * H))

    def test_dazn_lookup_requires_a_nearby_open_whole_card_and_us_evidence(self):
        from app.sports import dazn

        self.assertIsInstance(index._default_sources()["dazn"].__self__, dazn.Schedule)
        base = dict(SDB, league="Boxing", league_id="boxing", sport="Combat", teams=[], start=NOW + 2 * H)
        feeds = {"1": ("DAZN US 1", "", True), "2": ("Fight TV", "DAZN", True),
                 "3": ("DAZN UK 3", "", True), "4": ("DAZN 4", "Canada", True),
                 "5": ("DAZN", "", False), "6": ("NotDAZN", "", True)}
        rows = [dict(base, id=i, title="Fight " + i) for i in feeds]
        us = [{"name": "DAZN", "country": "US"}]
        rows.extend(dict(base, id=str(i), **({"title": "Show %d" % i, "broadcasts": us} | changes))
                    for i, changes in enumerate((dict(title="UFC 334: Main Card"), dict(title="UFC 335: Prelims"),
                                                 dict(final=True), dict(stop=NOW + 4 * H), dict(timed=False),
                                                 dict(start=NOW + 2 * D), dict(sport="Tennis"),
                                                 dict(broadcasts=[{"name": "DAZN", "country": "GB"}])), 10))
        self.fakes.sdb = {"20261211": rows}
        self.fakes.match = lambda *_: {"thesportsdb:" + k: [{"name": n, "group": g, "evidence": e}]
                                       for k, (n, g, e) in feeds.items()}
        lookup = mock.Mock(return_value=(NOW + 3 * H, NOW + 5 * H))
        index.refresh({"thesportsdb_key": "k"}, now=NOW + H, sources=dict(self.fakes.sources(), dazn=lookup),
                      sleep=lambda s: None)
        self.assertEqual([c.args[0]["title"] for c in lookup.call_args_list], ["Fight 1", "Fight 2"])
        self.assertEqual([g["guide_stop"] for g in index.followed([], [], ["thesportsdb:1", "thesportsdb:2"])],
                         [NOW + 5 * H] * 2)

    def test_optional_failures_do_not_change_schedule_coverage(self):
        search = mock.Mock(return_value=None)
        fns = dict(self.fakes.sources(), sportsdb_search=search)
        index.refresh({"thesportsdb_key": "k"}, now=NOW + H, sources=fns, sleep=lambda s: None)
        search.assert_called_once()
        self.assertEqual(index.status()["sources"]["thesportsdb"], "ok")

    def test_ongoing_event_search_waits_six_hours_across_midnight(self):
        row = dict(PREM, sport="Golf", teams=[], title="Open Championship", start=NOW + 5 * H, stop=NOW + D)
        search = mock.Mock(return_value=[])
        fns = dict(self.fakes.sources(), sportsdb_search=search,
                   espn=lambda day: [row] if day == "20261211" else [],
                   match=lambda config, games: {"espn:2": [{"name": "Golf"}]})
        for hours in (8, 11, 12, 14):
            index.refresh({"thesportsdb_key": "k"}, now=NOW + hours * H, sources=fns, sleep=lambda s: None)
            self.assertEqual(search.call_count, 2 if hours == 14 else 1)

    def test_fourteen_days_near_hourly_far_every_6_hours(self):
        asked = []
        fakes = {"espn": lambda day: asked.append(day) or []}
        index.refresh({}, now=NOW + 7 * D, sources=fakes, sleep=lambda s: None)
        self.assertEqual(len(asked), 14)
        self.assertEqual((asked[0], asked[-1]), ("20261218", "20261231"))
        del asked[:]
        index.refresh({}, now=NOW + 7 * D + H, sources=fakes, sleep=lambda s: None)
        self.assertEqual(asked, ["20261218", "20261219"])
        del asked[:]
        index.refresh({}, now=NOW + 7 * D + 6 * H, sources=fakes, sleep=lambda s: None)
        self.assertEqual(len(asked), 14)

    def merged(self, *pairs, country="Spain", sport=SOCCER):
        """The team names of a refresh where ESPN and TheSportsDB each name one side of each pair, by game."""
        espn = [dict(game("espn", "r%d" % i, "Liga", "l1", NOW + (5 + i) * H, (a, "e%d" % i), ("Opp %d" % i, "o%d" % i),
                          country=country), sport=sport) for i, (a, b) in enumerate(pairs)]
        sdb = [dict(game("thesportsdb", "s%d" % i, "Liga", "x1", NOW + (5 + i) * H, (b, "t%d" % i),
                         ("Opp %d" % i, "p%d" % i), country=country), sport=sport) for i, (a, b) in enumerate(pairs)]
        self.fakes.espn, self.fakes.sdb, self.fakes.tv = {"20261211": espn}, {"20261211": sdb}, {}
        self.refresh(NOW + H)
        return [len(index.games(NOW + (5 + i) * H, NOW + (5 + i) * H + 1)) == 1 for i in range(len(pairs))]

    def test_reserve_marks_are_one_side(self):
        self.assertEqual(self.merged(("Real Sociedad II", "Real Sociedad B"), ("Real Sociedad", "Real Sociedad B"),
                                     ("Real Sociedad II", "Real Sociedad")), [True, False, False])

    def test_spelling_and_city_suffix(self):
        self.assertEqual(self.merged(("Al Hazem", "Al-Hazm"), ("AlFateh", "Al Fateh"), ("Hertha BSC", "Hertha Berlin"),
                                     country="Saudi Arabia"), [True, True, True])

    def test_clubs_that_must_stay_apart(self):
        self.assertEqual(self.merged(("Al Ittihad", "Al Ittifaq"), ("Al Nassr", "Al Nasr"),
                                     ("Hertha Berlin", "Union Berlin"), ("Manchester City", "Manchester United"),
                                     ("AC Milan", "Milan Futuro"), country="Saudi Arabia"), [False] * 5)

    def test_womens_names_get_no_second_women(self):
        names = ["Chelsea Ladies", "Real Madrid Femenino", "Eintracht Frankfurt Frauen", "London City Lionesses",
                 "Arsenal Women", "Everton"]
        wsl = [game("espn", "w%d" % i, "Women's Super League", "w1", NOW + (5 + i) * H, (n, "a%d" % i),
                    ("Opp %d" % i, "b%d" % i)) for i, n in enumerate(names)]
        self.fakes.espn, self.fakes.sdb = {"20261211": wsl}, None
        self.refresh(NOW + H)
        got = [g["teams"][0]["name"] for g in index.games(NOW + 5 * H, NOW + 11 * H)]
        self.assertEqual(got, names[:5] + ["Everton Women"])

    def test_ladies_and_women_are_one_squad(self):
        self.assertEqual(self.merged(("Chelsea Ladies", "Chelsea Women"), ("Chelsea Femenino", "Chelsea")),
                         [True, False])

    def test_one_competition_under_each_sources_name_is_one_league(self):
        """Names as answered on Dec 11, 2026: ESPN "NCAA - Football" and "NCAA Men's Basketball", JustWatch "NCAA,
        Regular Season" (football and basketball) and "NCAA Division I, FBS Post Season", TheSportsDB "NCAA Division
        1 Football"."""
        US, FB, BB = "United States", "American Football", "Basketball"

        def g(source, gid, sport, league, league_id, start, away, home):
            return dict(game(source, gid, league, league_id, start, (away, ""), (home, ""), country=US), sport=sport)
        espn = [g("espn", "401862844", FB, "NCAA - Football", "football/college-football", NOW + 26 * H,
                  "Navy Midshipmen", "Army Black Knights"),
                g("espn", "401862900", FB, "NCAA - Football", "football/college-football", NOW + 8 * D,
                  "Toledo Rockets", "Boise State Broncos"),
                g("espn", "b1", BB, "NCAA Men's Basketball", "basketball/mens-college-basketball", NOW + 5 * H,
                  "Alabama State Hornets", "Hawaii Rainbow Warriors"),
                g("espn", "w1", BB, "NCAA Women's Basketball", "basketball/womens-college-basketball", NOW + 5 * H,
                  "Alabama State Hornets", "Hawaii Rainbow Warriors")]
        jw = [g("justwatch", "se-afb-1", FB, "NCAA, Regular Season", "scn-afb-7605686", NOW + 26 * H,
                "Navy Midshipmen", "Army Black Knights"),
              g("justwatch", "se-afb-2", FB, "NCAA Division I, FBS Post Season", "scn-afb-31053580", NOW + 8 * D,
                "Toledo Rockets", "Boise State Broncos"),
              g("justwatch", "se-afb-3", FB, "NCAA Division I, FBS Post Season", "scn-afb-31053580", NOW + 20 * H,
                "Prairie View A&M Panthers", "South Carolina State Bulldogs"),     # not on ESPN's scoreboard
              g("justwatch", "se-bkb-1", BB, "NCAA, Regular Season", "scn-bkb-44650965", NOW + 5 * H,
                "Alabama State Hornets", "Hawaii Rainbow Warriors"),
              g("justwatch", "se-bkb-2", BB, "NCAA, Regular Season", "scn-bkb-44650965", NOW + 6 * H,
                "Hawaii Hilo Vulcans", "Hawaii Pacific Sharks")]
        sdb = [g("thesportsdb", "2499436", FB, "NCAA Division 1 Football", "4479", NOW + 26 * H, "Navy", "Army")]
        index.refresh({"thesportsdb_key": "k"}, now=NOW + H, sleep=lambda s: None, sources={
            "espn": lambda day: espn if day == "20261211" else [],
            "justwatch": lambda c, day: jw if day == "20261211" else [], "justwatch_countries": lambda: ["US"],
            "sportsdb": lambda key, day: sdb if day == "20261211" else []})
        rows = {s["sport"]: [(l["name"], l["key"], l["games"]) for l in s["countries"][0]["leagues"]]
                for s in index.tree() if s["sport"] in (FB, BB)}
        self.assertEqual(rows[FB], [("NCAA - Football", "american-football/united-states/ncaa-football", 3)])
        self.assertEqual(rows[BB], [
            ("NCAA Men's Basketball", "basketball/united-states/ncaa-men-s-basketball", 2),
            ("NCAA Women's Basketball", "basketball/united-states/ncaa-women-s-basketball", 1)])
        bowl = index.games(NOW + 20 * H, NOW + 20 * H + 1)[0]
        self.assertEqual((bowl["key"], bowl["league"]["name"]), ("justwatch:se-afb-3", "NCAA - Football"))
        # every key that merged away still leads to the league it is now; a key that is a league leads nowhere
        ncaa = "american-football/united-states/ncaa-football"
        gone = ["american-football/united-states/ncaa-regular-season",
                "american-football/united-states/ncaa-division-i-fbs-post-season",
                "american-football/united-states/ncaa-division-1-football"]
        self.assertEqual(index.canonical("league", gone + [ncaa, "nope"]), dict.fromkeys(gone, ncaa))
        self.assertEqual(index.canonical("team", gone), {})
        self.assertEqual(index.canonical("league", []), {})

    def test_status_names_the_days_not_answered(self):
        """The first production build: JustWatch refused days 12 and 13 ahead in every country, and TheSportsDB
        the last day."""
        from app.sports import sources as told
        asked = []

        def justwatch(country, day):
            asked.append((country, day))
            if day >= "20261223":
                told.why["justwatch"] = "HTTP 503"
                return None
            return []

        def sportsdb(key, day):
            if day == "20261225":
                told.why["thesportsdb"] = "HTTP 429"
                return None
            return []
        fakes = {"espn": lambda day: [], "justwatch": justwatch, "justwatch_countries": lambda: ["DE", "ES", "US"],
                 "sportsdb": sportsdb}
        index.refresh({"thesportsdb_key": "k"}, now=NOW + 6 * H, sources=fakes, sleep=lambda s: None)
        self.assertEqual(index.status()["sources"], {"espn": "ok", "justwatch": "ok, 2 days not answered (HTTP 503)",
                                                     "thesportsdb": "ok, 1 day not answered (HTTP 429)"})
        # refused twice in a row: left alone for the rest of the refresh, no other country asked
        self.assertEqual([a for a in asked if a[1] >= "20261223"], [("US", "20261223"), ("US", "20261224")])
        self.assertEqual({c for c, _ in asked}, {"US"})
        del asked[:]
        fakes["justwatch"] = lambda country, day: asked.append((country, day)) or []
        fakes["sportsdb"] = lambda key, day: []
        index.refresh({"thesportsdb_key": "k"}, now=NOW + 6 * H + 600, sources=fakes, sleep=lambda s: None)
        self.assertEqual(sorted(a for a in asked if a[1] >= "20261223"),
                         [(c, d) for c in ("DE", "ES", "US") for d in ("20261223", "20261224")])
        self.assertEqual(index.status()["sources"], {"espn": "ok", "justwatch": "ok", "thesportsdb": "ok"})

    def test_espn_busy_after_an_answered_day_is_not_asked_again(self):
        from app.guide import schedule
        from app.sports import sources as told
        asked = []

        def espn(day):
            asked.append(day)
            told.why["espn"] = "HTTP 429"
            schedule._failed[("sports", "espn")] = events.clock()    # one scoreboard said 429, the others answered
            return []
        with mock.patch.dict(schedule._failed, clear=True):
            index.refresh({}, now=NOW + 6 * H, sources={"espn": espn}, sleep=lambda s: None)
        self.assertEqual(len(asked), 1)
        self.assertEqual(index.status()["sources"]["espn"], "not answered (HTTP 429)")

    def cold(self, countries, espn=None):
        """A first build in an empty folder with every source stubbed: the JustWatch reads, and the fakes."""
        shutil.rmtree(self.dir)
        os.mkdir(self.dir)
        asked = []

        def justwatch(country, day):
            asked.append((country, day))
            start = NOW + 2 * H + D * (int(day) - 20261211)
            return [dict(game("justwatch", "se-" + day, "Liga", "scn-1", start, ("Sevilla %s" % day, ""),
                              ("Betis %s" % day, ""), casts=[{"country": country, "name": "TV " + country,
                                                              "kind": "tv"}]), country="")]
        fakes = dict(self.fakes.sources(), justwatch=justwatch, justwatch_countries=lambda: list(countries))
        if espn:
            fakes["espn"] = espn
        return asked, fakes

    def test_a_first_build_reads_justwatch_44_times_not_364(self):
        countries = ["%s%s" % (a, b) for a in "ABC" for b in "ABCDEFGH"] + ["GB", "US"]     # 26, as JustWatch lists
        asked, fakes = self.cold(countries)
        index.refresh({"thesportsdb_key": "k"}, now=NOW, sources=fakes, sleep=lambda s: None)
        days = ["202612%02d" % d for d in range(11, 25)]
        self.assertEqual(len(asked), 14 + index.JW_LATER)
        self.assertEqual(len(asked), 44)
        self.assertEqual(asked[:14], [("US", d) for d in days])     # every day's events, from one country
        self.assertEqual(asked[14:], [(c, "20261211") for c in sorted(countries)[:25]] + [
            (c, "20261212") for c in sorted(countries)[:5]])        # then offers, near days first
        self.assertEqual(len(index.games(NOW, NOW + 14 * D, league="unamerican-football/intl/liga")), 14)
        self.assertEqual(index.status()["sources"]["justwatch"], "ok")

    def test_deferred_justwatch_countries_are_all_read_on_later_refreshes(self):
        countries = ["AU", "DE", "ES", "GB", "IN", "US"]
        asked, fakes = self.cold(countries)
        for hour in range(4):       # 14 x 5 deferred reads, 30 a refresh: 3 refreshes
            index.refresh({}, now=NOW + hour * H, sources=fakes, sleep=lambda s: None)
        days = ["202612%02d" % d for d in range(11, 25)]
        self.assertEqual({a for a in asked}, {(c, d) for c in countries for d in days})
        self.assertEqual(len([a for a in asked if a[0] != "US"]), 70)       # each once: nothing is due again yet
        last = index.games(NOW + 13 * D, NOW + 14 * D, league="unamerican-football/intl/liga")[0]
        self.assertEqual({b["country"] for b in last["broadcasts"]}, set(countries))
        del asked[:]
        index.refresh({}, now=NOW + 9 * H, sources=fakes, sleep=lambda s: None)     # and they are read again
        self.assertEqual(len([a for a in asked if a[0] != "US"]), index.JW_LATER)

    def test_a_country_that_never_answers_does_not_keep_the_others_unread(self):
        countries = ["DE", "FR", "US", "ZZ"]
        asked, fakes = self.cold(countries)
        answers = fakes["justwatch"]

        def justwatch(country, day):
            if country == "ZZ":
                raise OSError("HTTP 503")
            return answers(country, day)
        fakes["justwatch"] = justwatch
        for hour in range(3):       # 14 x 2 deferred reads of DE and FR: all read by the second refresh
            index.refresh({}, now=NOW + hour * H, sources=fakes, sleep=lambda s: None)
        days = ["202612%02d" % d for d in range(11, 25)]
        self.assertEqual({a for a in asked if a[0] in ("DE", "FR")}, {(c, d) for c in ("DE", "FR") for d in days})

    def test_a_kept_row_that_cannot_be_read_does_not_stop_later_refreshes(self):
        import sqlite3
        asked, fakes = self.cold(["US"])
        index.refresh({}, now=NOW, sources=fakes, sleep=lambda s: None)
        with sqlite3.connect(index.path()) as con:
            con.execute("UPDATE raw SET data = '{'")
        with self.assertLogs("coax", "WARNING"):
            index.refresh({}, now=NOW + H, sources=fakes, sleep=lambda s: None)
        self.assertEqual(index.status()["refreshed_at"], NOW + H)

    def test_a_first_build_is_ready_once_espn_is_in(self):
        seen = []
        asked, fakes = self.cold(["US"])
        first = fakes["justwatch"]

        def justwatch(country, day):
            if not seen:
                seen.append((index.status(), [g["key"] for g in index.games(NOW, NOW + D)]))
            return first(country, day)
        fakes["justwatch"] = justwatch
        index.refresh({"thesportsdb_key": "k"}, now=NOW, sources=fakes, sleep=lambda s: None)
        status, keys = seen[0]
        self.assertEqual((status["state"], keys), ("ready", ["espn:1", "espn:2"]))
        self.assertEqual(status["sources"], {"espn": "ok", "justwatch": "not read yet", "thesportsdb": "not read yet"})
        self.assertEqual(index.status()["sources"], {"espn": "ok", "justwatch": "ok", "thesportsdb": "ok"})
        self.assertEqual(len(index.games(NOW, NOW + D)), 3)

    def test_on_publish_fires_at_the_intermediate_publish(self):
        # The hook main.start_sports uses to plan game channels from the ESPN-only cold-start publish
        # instead of waiting for the full build (Dec 2026 review): it fires once, when the index first
        # reads ready, before any JustWatch read.
        order, seen = [], []
        asked, fakes = self.cold(["US"])
        real_justwatch = fakes["justwatch"]

        def justwatch(country, day):
            order.append("justwatch")
            return real_justwatch(country, day)

        def hook():
            order.append("hook")
            seen.append((index.status()["state"], len(index.games(NOW, NOW + D))))
        fakes["justwatch"] = justwatch
        index.refresh({"thesportsdb_key": "k"}, now=NOW, sources=fakes, sleep=lambda s: None, on_publish=hook)
        self.assertEqual(seen, [("ready", 2)])                    # ESPN's two games, ready at the hook
        self.assertEqual(order[0], "hook")                        # ...before the first JustWatch read

    def test_no_index_yet(self):
        os.remove(index.path())
        self.assertEqual(index.tree(), [])
        self.assertEqual(index.status()["state"], "building")


class TeamBucketTest(unittest.TestCase):
    NAMES = ["Kansas", "Kansas State", "KC", "Kansas City", "NY Jets", "New York Jets", "PSG", "Paris Saint-Germain",
             "FC Wrexham", "Wrexham", "Devils", "New Jersey Devils", "Real Sociedad", "Manchester United",
             "Man United", "Inter Miami CF", "Inter Miami", "Club America", "America"]

    def test_names_that_match_share_a_key(self):
        for a in self.NAMES:
            for b in self.NAMES:
                if events._same_team(a, b, 0) or events._same_team(a, b, 1):
                    self.assertTrue(index._bucket_keys(a) & index._bucket_keys(b), (a, b))

    def test_thousands_of_teams_build_fast(self):
        rnd = random.Random(7)
        syll = ["ka", "lo", "mi", "ra", "te", "su", "no", "be", "do", "fi", "gu", "ha", "ze", "vo", "pa", "ri"]
        words = {frozenset(("".join(rnd.choice(syll) for _ in range(3)), "".join(rnd.choice(syll) for _ in range(3))))
                 for _ in range(4100)}
        names = sorted(" ".join(sorted(w)).title() for w in words if len(w) == 2)[:4000]
        games = [game("espn", str(i), "League %d" % (i % 40), "l%d" % (i % 40), NOW + H + i,
                      (names[2 * i], "a%d" % i), (names[2 * i + 1], "b%d" % i)) for i in range(len(names) // 2)]
        raw = {("espn", "", "20261211"): (NOW, games)}
        began = time.monotonic()
        built = index._build(raw, NOW)
        # comparing every pair of 4,000 names takes minutes; 10 s leaves room for a loaded test runner (3.5 s seen)
        self.assertLess(time.monotonic() - began, 10)
        self.assertEqual(len(built["teams"]), len(names))
        # the same games from a second source find the teams already there: no new team
        again = [dict(g, source="thesportsdb", id="s" + g["id"],
                      teams=[dict(t, id="x" + t["id"]) for t in g["teams"]]) for g in games]
        raw[("thesportsdb", "", "20261211")] = (NOW, again)
        self.assertEqual(len(index._build(raw, NOW)["teams"]), len(names))


FIX = os.path.join(os.path.dirname(__file__), "fixtures", "sports")
FP3, QUALI, RACE = 1796466600, 1796479200, 1796562000   # Abu Dhabi 2026: Dec 5 10:30 and 14:00, Dec 6 13:00 UTC
FRIDAY = FP3 - D


def sportsdb(name):
    with open(os.path.join(FIX, name), encoding="utf-8") as f:
        return [sources._sportsdb_game(e) for e in json.load(f)["events"]]


def session(source, gid, title, start, league="Formula 1", country=""):
    return {"source": source, "id": gid, "sport": "Motorsport", "country": country, "league": league,
            "league_id": "", "kind": "league", "start": start, "stop": None, "title": title, "teams": [],
            "broadcasts": []}


def built(*answers):
    raw = {(games[0]["source"], str(i), "20261205"): (FRIDAY, list(games)) for i, games in enumerate(answers)}
    return [(g["key"], g["title"], [m["source"] for m in g["sources_of"]])
            for g in index._build(raw, FRIDAY)["games"]]


class TeamlessTest(unittest.TestCase):
    """One session of a racing weekend under each source's own title. TheSportsDB's rows are its real answer of
    Dec 11, 2026 (free key, 3 events a day). ESPN's are shaped like sources._espn_games: its event name carries the
    sponsor (racing-f1-20260501.json); this weekend's was not fetched."""

    def test_a_session_of_two_sources_is_one_game(self):
        tsdb = sportsdb("sportsdb-eventsday-2026-12-05-motorsport.json")
        self.assertEqual([(g["title"], g["league"], g["start"]) for g in tsdb], [
            ("Abu Dhabi Grand Prix Practice 3", "Formula 1", FP3),
            ("Abu Dhabi Grand Prix Qualifying", "Formula 1", QUALI),
            ("Abu Dhabi Sprint Race", "Formula 2", FP3 + 90 * 60)])       # no time given: its date's noon
        self.assertEqual([g.get("timed") for g in tsdb], [None, None, False])
        tsdb.append(dict(tsdb[0], id="2408226", title="Abu Dhabi Grand Prix", start=RACE))  # the race: the bare name
        espn = [session("espn", "1", "Etihad Airways Abu Dhabi Grand Prix Practice 3", FP3),
                session("espn", "2", "Etihad Airways Abu Dhabi Grand Prix Qualifying", QUALI),
                session("espn", "3", "Etihad Airways Abu Dhabi Grand Prix Race", RACE + 300)]
        both = ["espn", "thesportsdb"]
        self.assertEqual(built(espn, tsdb), [
            ("espn:1", "Etihad Airways Abu Dhabi Grand Prix Practice 3", both),
            ("thesportsdb:2409307", "Abu Dhabi Sprint Race", ["thesportsdb"]),
            ("espn:2", "Etihad Airways Abu Dhabi Grand Prix Qualifying", both),
            ("espn:3", "Etihad Airways Abu Dhabi Grand Prix Race", both)])
        raw = {("espn", "", "20261205"): (FRIDAY, espn), ("thesportsdb", "", "20261205"): (FRIDAY, tsdb)}
        leagues = index._build(raw, FRIDAY)["leagues"]      # and so one Formula 1, not one per race's country
        self.assertEqual([k for k in leagues if k.endswith("/formula-1")], ["motorsport/intl/formula-1"])   # not the venue

    def test_an_untimed_session_takes_the_timed_copys_start(self):
        f2 = sportsdb("sportsdb-eventsday-2026-12-05-motorsport.json")[2:]      # "Abu Dhabi Sprint Race", no time
        noon = FP3 + 90 * 60

        def got(*timed):
            raw = {("thesportsdb", "", "20261205"): (FRIDAY, f2), ("justwatch", "US", "20261205"): (FRIDAY, list(timed))}
            return [(g["key"], g["start"], g["timed"], len(g["sources_of"])) for g in index._build(raw, FRIDAY)["games"]]

        def jw(gid, title, start, league="Formula 2"):
            return session("justwatch", gid, title, start, league)
        alone = [("thesportsdb:2409307", noon, False, 1)]
        self.assertEqual(got(), alone)
        self.assertEqual(got(jw("s", "Abu Dhabi Grand Prix 2026 sprint", noon + 3 * H)),
                         [("justwatch:s", noon + 3 * H, True, 2)])
        # its date may be the venue's: a session late on Dec 4 or early on Dec 6 in UTC is still that day somewhere
        self.assertEqual(got(jw("s", "Abu Dhabi sprint", noon - 14 * H)), [("justwatch:s", noon - 14 * H, True, 2)])
        self.assertEqual(got(jw("s", "Abu Dhabi sprint", noon + 23 * H)), [("justwatch:s", noon + 23 * H, True, 2)])
        self.assertEqual(len(got(jw("s", "Abu Dhabi sprint", noon + 25 * H))), 2)
        self.assertEqual(len(got(jw("s", "Abu Dhabi sprint", noon - 27 * H))), 2)
        # the one on its UTC date wins over one a day off; two on its date (sprint qualifying, sprint) join nothing
        self.assertEqual(got(jw("q", "Abu Dhabi sprint", noon - 14 * H), jw("s", "Abu Dhabi sprint", noon + 2 * H)),
                         [("justwatch:q", noon - 14 * H, True, 1), ("justwatch:s", noon + 2 * H, True, 2)])
        self.assertEqual(len(got(jw("q", "Abu Dhabi sprint", noon - 4 * H), jw("s", "Abu Dhabi sprint", noon + 2 * H))), 3)
        # never another series, session or number
        self.assertEqual(len(got(jw("s", "Abu Dhabi sprint", noon + 2 * H, "Formula 1"))), 2)
        self.assertEqual(len(got(jw("s", "Abu Dhabi Grand Prix race", noon + 2 * H))), 2)
        self.assertEqual(len(got(jw("s", "Abu Dhabi sprint 2", noon + 2 * H))), 2)

    def test_a_golf_round_joins_the_tournament_that_spans_it(self):
        tsdb = sportsdb("sportsdb-eventsday-golf.json")       # premium answers of Nov 15 and Dec 13, 2026

        def espn(gid, title, start, stop):
            return dict(session("espn", gid, title, start, "DP World Tour"), sport="Golf", stop=stop)
        dubai = espn("401822709", "DP World Tour Championship", 1794459600, 1794718800)     # Nov 12 to 15, 05:00Z
        mauritius = espn("401921634", "AfrAsia Bank Mauritius Open", 1796878800, 1797138000)    # Dec 10 to 13
        raw = {("espn", "", "20261112"): (0, [dubai, mauritius]), ("thesportsdb", "", "20261115"): (0, tsdb)}
        got = {g["key"]: [m["id"] for m in g["sources_of"]] for g in index._build(raw, 1794459600)["games"]}
        self.assertEqual(got["espn:401822709"], ["401822709", "2360241"])         # "... DUBAI Final Round"
        self.assertEqual(got["espn:401921634"], ["401921634", "2607599"])         # "...  Final Round", untimed
        self.assertEqual(len(got), 5)       # the Japan, Sunshine and Asian tour rounds stay on their own
        # still one game on the final day, to its end (ESPN's endDate is that day's 00:00 Eastern)
        for now, key, round_id in ((1794729600, "espn:401822709", "2360241"),      # Nov 15 08:00Z
                                   (1797163200, "espn:401921634", "2607599")):     # Dec 13 12:00Z
            games = {g["key"]: g for g in index._build(raw, now)["games"]}
            self.assertEqual([m["id"] for m in games[key]["sources_of"]], [key[5:], round_id])
            self.assertNotIn("thesportsdb:" + round_id, games)
        self.assertEqual(games["espn:401921634"]["stop"], 1797138000 + D)
        # two tournaments that fit join nothing
        raw[("espn", "", "20261112")] = (0, [dubai, dict(dubai, id="2", title="DP World Tour Championship Dubai")])
        got = {g["key"]: len(g["sources_of"]) for g in index._build(raw, 1794459600)["games"]}
        self.assertEqual((got["espn:401822709"], got["espn:2"], got["thesportsdb:2360241"]), (1, 1, 1))

    def test_a_teamless_event_is_filed_by_its_series_not_its_venue(self):
        # TheSportsDB's strCountry is the venue: "European Tour" golf sat under Mauritius on production (Dec 12, 2026)
        tsdb = sportsdb("sportsdb-eventsday-golf.json")
        darts = dict(tsdb[0], id="d1", sport="Darts", league="PDC Darts", league_id="4554", country="England",
                     title="World Championship")
        pga = dict(tsdb[0], id="p1", league="PGA Tour", league_id="4425", country="Bahamas", title="Hero World Challenge")
        espn_pga = dict(session("espn", "e1", "Hero World Challenge", 1797638400, "PGA TOUR", "United States"),
                        sport="Golf")
        wwe = dict(darts, id="w1", sport="Combat", league="WWE", league_id="4444", country="Saudi Arabia",
                   title="WWE Saturday Night's Main Event")
        raw = {("thesportsdb", "", "20261115"): (0, tsdb + [darts, pga, wwe]), ("espn", "", "20261218"): (0, [espn_pga])}
        leagues = {(lg["name"], lg["country"]) for lg in index._build(raw, 1794459600)["leagues"].values()}
        self.assertEqual(leagues, {("European Tour", ""), ("Japan Golf Tour", "Japan"),
                                   ("South African Sunshine Tour", "South Africa"), ("Asian Tour", ""),
                                   ("PDC Darts", ""), ("PGA TOUR", "United States"),     # one league with ESPN's
                                   ("WWE", "United States")})
        # a game with two sides keeps its country
        sides = sportsdb("sportsdb-eventsday-2026-12-12.json")
        self.assertEqual({g["country"] for g in sides if g.get("teams")} - {""},
                         {lg["country"] for lg in index._build({("thesportsdb", "", "20261212"): (0, sides)},
                                                                 sides[0]["start"])["leagues"].values()} - {""})

    def test_an_untimed_game_stays_on_its_date_without_a_clock(self):
        f2 = sportsdb("sportsdb-eventsday-2026-12-05-motorsport.json")[2:]
        noon = FP3 + 90 * 60
        raw = {("thesportsdb", "", "20261205"): (FRIDAY, f2)}
        self.assertEqual(len(index._build(raw, noon + 24 * H)["games"]), 1)     # not gone 3 h after "its start"
        self.assertEqual(index._build(raw, noon + 24 * H + 1)["games"], [])
        folder, old = tempfile.mkdtemp(), guide.CACHE_DIR
        guide.CACHE_DIR = folder
        try:
            index._write({}, {}, {}, {}, index._build(raw, FRIDAY))
            self.assertEqual([(g["start"], g["timed"]) for g in index.starting(noon - 12 * H, noon + 12 * H,
                                                                               "Motorsport")], [(noon, False)])
        finally:
            guide.CACHE_DIR = old
            shutil.rmtree(folder)

    def test_a_numbered_and_an_unnumbered_session_are_one_game_when_nothing_else_fits(self):
        def got(*jw):
            espn = [session("espn", "1", "Monaco Grand Prix Practice 1", FP3, "Formula 2"),
                    session("espn", "2", "Monaco Grand Prix Practice 2", FP3 + 4 * H, "Formula 2")]
            return [(key, sources) for key, _, sources in built(espn, list(jw))]

        def jw(gid, title, gap, league="Formula 2"):
            return session("justwatch", gid, title, FP3 + gap, league)
        both = ["espn", "justwatch"]
        self.assertEqual(got(jw("p", "Monaco practice", 600)), [("espn:1", both), ("espn:2", ["espn"])])
        self.assertEqual(got(jw("p", "Monaco practice", 4 * H)), [("espn:1", ["espn"]), ("espn:2", both)])
        self.assertEqual(len(got(jw("p", "Monaco practice", 2 * H))), 3)                   # near neither
        self.assertEqual(len(got(jw("p", "Monaco practice", 600, "Formula 3"))), 3)        # another series
        self.assertEqual(len(got(jw("p", "Monaco qualifying", 600))), 3)                   # another session
        # ambiguous: two unnumbered practices near practice 1, or one near two numbered ones
        self.assertEqual(len(got(jw("p", "Monaco practice", 600), jw("q", "Monaco free practice", -600))), 4)
        two = [session("espn", "1", "Monaco Practice 1", FP3, "Formula 2"),
               session("espn", "2", "Monaco Practice 2", FP3 + 1200, "Formula 2")]
        self.assertEqual(len(built(two, [jw("p", "Monaco practice", 600)])), 3)

    def test_other_sessions_stay_apart(self):
        def apart(a, b, league="Formula 1", source="thesportsdb", gap=20 * 60, espn="Formula 1"):
            return len(built([session("espn", "1", a, FP3, espn)], [session(source, "2", b, FP3 + gap, league)])) == 2
        self.assertFalse(apart("Miami Grand Prix Practice 1", "Miami GP Practice 1"))
        self.assertTrue(apart("Miami Grand Prix Practice 1", "Miami GP Practice 2"))       # never by the clock alone
        self.assertTrue(apart("Miami Grand Prix Sprint", "Miami GP"))                      # a sprint is not the race
        self.assertTrue(apart("Miami Grand Prix Sprint Shootout", "Miami GP Sprint", gap=19 * H))
        self.assertTrue(apart("Miami Grand Prix Race", "Miami E-Prix", league="Formula E"))
        self.assertTrue(apart("Miami Grand Prix Race", "Miami GP", source="espn"))         # one source's two games
        # ESPN's and JustWatch's real names of one series
        self.assertFalse(apart("SpeedyCash.com 250", "NASCAR Craftsman Truck Series at Texas SpeedyCash.com 250",
                               league="NASCAR Craftsman Truck Series", source="justwatch", espn="NASCAR Truck Series"))

    def test_a_series_is_not_its_sister_series(self):
        same = (("NASCAR Truck Series", "NASCAR Craftsman Truck Series"), ("Formula 1", "FIA Formula 1 World Championship"),
                ("Formula 2", "FIA Formula 2 Championship"), ("Formula 1", "Formula 1"),
                ("NASCAR O'Reilly Auto Parts Series", "NASCAR O'Reilly Series"), ("IndyCar", "NTT IndyCar Series"))
        other = (("Formula 1", "Formula 1 Academy"), ("Formula 1", "Formula 2"), ("Formula E", "Formula"),
                 ("NASCAR", "NASCAR Cup Series"), ("NASCAR Series", "NASCAR Truck Series"),
                 ("NASCAR Series", "NASCAR Xfinity Series"), ("IndyCar", "IndyCar NXT"), ("Indy", "Indy Lights"),
                 ("World Rally Championship", "World Rally Championship 2"), ("Formula 3", "FIA Formula 3 Women"),
                 ("W Series", "Series"), ("Supercars", "Supercars Sprint"), ("Formula 4", "Formula 4 Junior"),
                 ("", "Formula 1"))
        for a, b in same:
            self.assertTrue(index._series(a, b) and index._series(b, a), (a, b))
        for a, b in other:
            self.assertFalse(index._series(a, b) or index._series(b, a), (a, b))
        # the same session, the same minute: only the league name keeps the Academy's race out of Formula 1's
        f1 = [session("espn", "1", "Miami Grand Prix Race", FP3)]
        for title, league, n in (("Miami race", "Formula 1 Academy", 2), ("Miami race", "Formula 1", 1)):
            self.assertEqual(len(built(f1, [session("justwatch", "2", title, FP3 + 600, league)])), n, league)
            self.assertEqual(len(built([session("justwatch", "2", title, FP3 + 600, league)], f1)), n, league)

    def test_a_fight_card_of_two_sources_is_one_game_by_its_title(self):
        tsdb = sportsdb("sportsdb-eventsday-2026-12-12-fighting.json")
        espn = dict(session("espn", "600", "UFC 335: Oliveira vs. Lopes", tsdb[2]["start"],
                            "Ultimate Fighting Championship"), sport="Combat")
        self.assertEqual([x for x in built([espn], tsdb) if "UFC" in x[1]],
                         [("espn:600", "UFC 335: Oliveira vs. Lopes", ["espn", "thesportsdb"])])


if __name__ == "__main__":
    unittest.main()


class SourcePluginTest(unittest.TestCase):
    """A source is one class in plugins.SOURCES: the index reads what it yields, files its games, and shows its
    status; a source that cannot run shows "off"."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.old, guide.CACHE_DIR = guide.CACHE_DIR, self.dir

    def tearDown(self):
        guide.CACHE_DIR = self.old
        shutil.rmtree(self.dir)

    def test_a_new_source_is_read_and_listed(self):
        from unittest import mock
        from app.sports import plugins
        bkfc = dict(game("cards", "7", "BKFC", "bkfc", NOW + 4 * H, ("A", "1"), ("B", "2"), country=""),
                    teams=[], title="BKFC 97")

        class Cards:
            NAME, FIRST = "cards", False

            def enabled(self, config):
                return True

            def reads(self, config, fns, days, ctx):
                yield plugins.Read("cards", "", days["eastern"][0], 0, lambda: [bkfc])

        class Off(Cards):
            NAME = "off"

            def enabled(self, config):
                return False

        added = plugins.SOURCES + (Cards(), Off())
        with mock.patch.object(plugins, "SOURCES", added), \
                mock.patch.object(index, "SOURCES", tuple(p.NAME for p in added)):
            index.refresh({}, now=NOW, sources=Fakes().sources(), sleep=lambda s: None)
            self.assertEqual(index.status()["sources"]["cards"], "ok")
            self.assertEqual(index.status()["sources"]["off"], "off")
        self.assertIn("BKFC 97", [g["title"] for g in index.games(NOW, NOW + D)])


class CrossBorderLeagueTest(unittest.TestCase):
    def test_an_nll_game_in_canada_is_the_one_espn_files_in_the_united_states(self):
        # ESPN's NLL board and TheSportsDB's row of the same game (Dec 18, 2026): TheSportsDB says "Canada", the venue
        with open(os.path.join(FIX, "lacrosse-nll-20261218.json"), encoding="utf-8") as f:
            event = json.load(f)["events"][0]
        nll = sources._league("lacrosse", {"slug": "nll", "id": "501", "name": "National Lacrosse League"})
        espn = sources._espn_games(event, "lacrosse", nll)
        rock = [g for g in sportsdb("sportsdb-eventsday-new-sports.json") if g["title"] == "Toronto Rock vs Saskatchewan Rush"]
        raw = {("espn", "lacrosse/nll", "20261218"): (NOW, espn), ("thesportsdb", "", "20261219"): (NOW, rock)}
        built = index._build(raw, NOW)
        self.assertEqual([(g["league_key"], len(g["sources_of"])) for g in built["games"]],
                         [("lacrosse/united-states/national-lacrosse-league", 2)])
        self.assertEqual(sorted(built["teams"]), ["lacrosse/united-states/saskatchewan-rush",
                                                  "lacrosse/united-states/toronto-rock"])

    def test_a_sportsdb_league_espn_also_lists_is_filed_where_espn_files_it(self):
        # production's raw answers for Dec 12, 2026: TheSportsDB put two NHL games in Canada, where they were played
        with open(os.path.join(FIX, "index-nhl-20261212.json"), encoding="utf-8") as f:
            games = json.load(f)["games"]
        raw = {(s, "", "20261212"): (NOW, [g for g in games if g["source"] == s]) for s in ("espn", "thesportsdb")}
        built = index._build(raw, NOW)
        self.assertEqual([(g["league_key"], len(g["sources_of"])) for g in built["games"]],
                         [("hockey/united-states/national-hockey-league", 2)] * 2)
        self.assertEqual({k.rsplit("/", 1)[0] for k in built["teams"]}, {"hockey/united-states"})
        self.assertEqual(set(built["leagues"]), {"hockey/united-states/national-hockey-league"})

    def test_a_sportsdb_league_is_filed_in_one_country_not_by_venue(self):
        # production, Dec 12, 2026: TheSportsDB put the AHL under Canada for its games in Canada and under the
        # United States for the others, with its clubs twice; Club Friendlies went 2 to Finland and 2 to Brazil
        def ahl(gid, away, home, country, day):
            return dict(game("thesportsdb", gid, "American AHL", "4738", NOW + day * D, away, home,
                             country=country), sport="Hockey")
        marlies, rocket = ("Toronto Marlies", "t1"), ("Laval Rocket", "t2")
        bears, amerks = ("Hershey Bears", "t3"), ("Rochester Americans", "t4")
        games = [ahl("1", bears, marlies, "Canada", 1), ahl("2", marlies, amerks, "United States", 2),
                 ahl("3", rocket, bears, "United States", 3), ahl("4", amerks, rocket, "Canada", 4),
                 ahl("5", marlies, bears, "United States", 5), ahl("6", rocket, amerks, "United States", 6)]
        friendlies = [game("thesportsdb", "f%d" % i, "Club Friendlies", "4569", NOW + i * H, ("A%d" % i, "a%d" % i),
                           ("B%d" % i, "b%d" % i), country=c) for i, c in enumerate(("Finland", "Brazil") * 2)]
        built = index._build({("thesportsdb", "", "20261212"): (NOW, games + friendlies)}, NOW)
        self.assertEqual(set(built["leagues"]), {"hockey/united-states/american-ahl",
                                                 "unamerican-football/intl/club-friendlies"})
        self.assertEqual(sorted(k for k in built["teams"] if k.startswith("hockey/")), [
            "hockey/united-states/hershey-bears", "hockey/united-states/laval-rocket",
            "hockey/united-states/rochester-americans", "hockey/united-states/toronto-marlies"])
        self.assertEqual(built["leagues"]["unamerican-football/intl/club-friendlies"]["kind"], "international")

    def test_a_sportsdb_leagues_country_counts_the_games_that_are_over_too(self):
        # the European Women's Handball Championship (production, Dec 12, 2026): 3 games in Romania, 3 in Poland,
        # and once Romania's were over, only Poland's left in the window
        def euro(gid, start, country):
            return dict(game("thesportsdb", gid, "European Womens Handball Championship", "4893", start,
                             ("Norway", "n%s" % gid), ("Denmark", "d%s" % gid), country=country), sport="Handball")
        games = [euro("r%d" % i, NOW - 10 * H + i * H, "Romania") for i in range(3)] + [
            euro("p%d" % i, NOW + H + i * H, "Poland") for i in range(3)]
        built = index._build({("thesportsdb", "", "20261211"): (NOW, games)}, NOW)
        self.assertEqual({g["league_key"] for g in built["games"]},
                         {"handball/intl/european-womens-handball-championship"})

    def test_an_international_club_competition_beats_the_venue_majority(self):
        # production, Dec 12, 2026: Basketball Champions League Americas, 2 of 3 games in Argentina
        games = [dict(game("thesportsdb", str(i), "Basketball Champions League Americas", "5100", NOW + i * H,
                           ("Flamengo", "f%d" % i), ("Quimsa", "q%d" % i), country=c), sport="Basketball")
                 for i, c in enumerate(("Argentina", "Argentina", "Brazil"))]
        built = index._build({("thesportsdb", "", "20261212"): (NOW, games)}, NOW)
        self.assertEqual(set(built["leagues"]), {"basketball/intl/basketball-champions-league-americas"})

    def test_the_uk_elite_ice_hockey_league_is_the_united_kingdoms(self):
        # production, Dec 12, 2026: 5 games in Scotland, 2 in England, 1 in Northern Ireland
        games = [dict(game("thesportsdb", str(i), "UK Elite Ice Hockey League", "4381", NOW + i * H,
                           ("Fife Flyers", "f%d" % i), ("Belfast Giants", "b%d" % i), country=c), sport="Hockey")
                 for i, c in enumerate(["Scotland"] * 5 + ["England"] * 2 + ["Northern Ireland"])]
        built = index._build({("thesportsdb", "", "20261211"): (NOW, games)}, NOW)
        self.assertEqual(set(built["leagues"]), {"hockey/united-kingdom/uk-elite-ice-hockey-league"})


class KeyMoveTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.old, guide.CACHE_DIR = guide.CACHE_DIR, self.dir
        self.fakes = Fakes()

    def tearDown(self):
        guide.CACHE_DIR = self.old
        shutil.rmtree(self.dir)

    def test_a_build_without_espns_copy_keeps_the_country_espn_gave(self):
        # the PWHL: ESPN files it in the United States, TheSportsDB's venues are mostly in Canada
        def pwhl(source, gid, lid, start, country):
            return dict(game(source, gid, "PWHL", lid, start, ("Boston Fleet", "b"), ("Toronto Sceptres", "t"),
                             country=country), sport="Hockey")
        self.fakes.espn = {"20261211": [pwhl("espn", "1", "hockey/pwhl", NOW + 2 * H, "")]}
        self.fakes.sdb = {"20261211": [pwhl("thesportsdb", "s1", "5928", NOW + 2 * H, "Canada")],
                          "20261212": [pwhl("thesportsdb", "s2", "5928", NOW + D, "Canada")],
                          "20261213": [pwhl("thesportsdb", "s3", "5928", NOW + 2 * D, "United States")]}
        refresh = lambda now: index.refresh({"thesportsdb_key": "k"}, now=now, sources=self.fakes.sources(),
                                            sleep=lambda s: None)
        refresh(NOW)
        self.assertEqual({g["league_key"] for g in index.games(NOW, NOW + 3 * D)}, {"hockey/united-states/pwhl"})
        refresh(NOW + 8 * H)     # the game ESPN and TheSportsDB shared is over
        self.assertEqual({g["league_key"] for g in index.games(NOW, NOW + 3 * D)}, {"hockey/united-states/pwhl"})

    def test_every_key_change_leads_on_to_the_key_now_through_a_chain_and_never_a_loop(self):
        # one TheSportsDB league whose games move country from build to build, as a venue majority can
        def league(where, start):
            return [game("thesportsdb", "%s%d" % (where, i), "Nordic Cup", "77", start + i * 60, ("Alpha", "a"),
                         ("Beta", "b"), country=where) for i in range(2)]
        keys = {c: ("unamerican-football/%s/nordic-cup" % c.lower(), "unamerican-football/%s/alpha" % c.lower())
                for c in ("Finland", "Brazil", "Sweden")}
        self.fakes.espn = {}
        for step, (where, then) in enumerate((("Finland", None), ("Brazil", "Finland"), ("Sweden", "Brazil"),
                                              ("Finland", "Sweden"))):
            now = NOW + step * 2 * D    # 2 days apart: the last build's games are no longer kept, nor counted
            day = time.strftime("%Y%m%d", time.gmtime(now))
            self.fakes.sdb = {day: league(where, now + H)}
            index.refresh({"thesportsdb_key": "k"}, now=now, sources=self.fakes.sources(), sleep=lambda s: None)
            league_key, team_key = keys[where]
            self.assertTrue(index.exists("league", league_key) and index.exists("team", team_key))
            others = [c for c in keys if c != where and (step > 1 or c == then)]
            self.assertEqual(index.canonical("league", [keys[c][0] for c in keys]),
                             {keys[c][0]: league_key for c in others}, where)
            self.assertEqual(index.canonical("team", [keys[c][1] for c in keys]),
                             {keys[c][1]: team_key for c in others}, where)


class StationsOfTest(unittest.TestCase):
    """The tuner call-sign map, built from a Gracenote lineup index on disk: keys normalized to the
    matcher's form, affiliate codes inverted to network names, and no index means no map."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.old = guide.CACHE_DIR
        guide.CACHE_DIR = self.dir
        self.addCleanup(setattr, guide, "CACHE_DIR", self.old)

    def write_index(self, stations):
        with open(os.path.join(self.dir, "gracenote-index-USA94112.json"), "w", encoding="utf-8") as f:
            json.dump({"stations": stations, "lineups": 1, "problems": []}, f)

    def config(self):
        return {"gracenote": {"regions": [{"country": "USA", "postal": "94112"}]}}

    def test_call_signs_normalized_and_affiliates_inverted(self):
        # Gracenote writes "KTVULD" and "WCBS-TV"; a tuner writes "KTVU-HD". Both must land as
        # "KTVU" / "WCBS", and the affiliate code "TELE" must come back as the network "TELEMUNDO".
        self.write_index({
            "1": {"station_id": "1", "call_sign": "KTVULD", "name": "KTVU-LD", "type": "TV",
                  "affiliate": "FOX", "langs": [], "logo": "", "lineups": [], "countries": [], "outside": False},
            "2": {"station_id": "2", "call_sign": "WCBS-TV", "name": "WCBS-TV", "type": "TV",
                  "affiliate": "CBS", "langs": [], "logo": "", "lineups": [], "countries": [], "outside": False},
            "3": {"station_id": "3", "call_sign": "WNJU", "name": "Telemundo WNJU", "type": "TV",
                  "affiliate": "TELE", "langs": [], "logo": "", "lineups": [], "countries": [], "outside": False},
            "4": {"station_id": "4", "call_sign": "KQED", "name": "KQED", "type": "TV",
                  "affiliate": "", "langs": [], "logo": "", "lineups": [], "countries": [], "outside": False},
        })
        self.assertEqual(index._stations_of(match, self.config()),
                         {"calls": {"KTVU": "FOX", "WCBS": "CBS", "WNJU": "TELEMUNDO"}})

    def test_no_index_or_no_region_is_no_map(self):
        self.assertIsNone(index._stations_of(match, self.config()))          # nothing on disk yet
        self.assertIsNone(index._stations_of(match, {"gracenote": {"regions": []}}))
        self.assertIsNone(index._stations_of(match, {}))

    def test_a_corrupt_index_is_no_map(self):
        # A truncated or wrong-shaped index file loses the tuner tier, never the match.
        with open(os.path.join(self.dir, "gracenote-index-USA94112.json"), "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertIsNone(index._stations_of(match, self.config()))

    def test_a_shared_call_sign_keeps_the_first_affiliate(self):
        # Two stations normalizing to one key (a main and its "-DT" twin) keep the first affiliate.
        self.write_index({
            "1": {"station_id": "1", "call_sign": "KTVU", "name": "KTVU", "type": "TV",
                  "affiliate": "FOX", "langs": [], "logo": "", "lineups": [], "countries": [], "outside": False},
            "2": {"station_id": "2", "call_sign": "KTVU-DT", "name": "KTVU-DT", "type": "TV",
                  "affiliate": "CW", "langs": [], "logo": "", "lineups": [], "countries": [], "outside": False},
        })
        self.assertEqual(index._stations_of(match, self.config()), {"calls": {"KTVU": "FOX"}})
