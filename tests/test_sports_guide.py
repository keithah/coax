"""app.sports.guide: which followed games get a game channel, their numbers, the daily cap and its overflow."""

import unittest
import zoneinfo

from app.sports import guide

NOW = 1797012000    # Fri Dec 11, 2026 18:00 UTC
H = 3600
SOCCER = "Unamerican Football"


def game(key, start, league="l/epl", teams=("t/a", "t/b"), sport=SOCCER, sources=True, stop=None, provider="p1"):
    return {"key": key, "sport": sport, "league_key": league, "league": {"key": league, "name": "League"},
            "start": start, "stop": stop, "title": key, "teams": [{"key": t, "name": t} for t in teams],
            "sources": [{"provider": provider}] if sources else []}


def cfg(*entries, providers=("p1", "p2")):
    return {"timezone": "UTC",
            "sports": {"guide": [{"kind": k, "key": v} for k, v in entries]},
            "providers": [{"id": p} for p in providers]}


class SessionTest(unittest.TestCase):
    def test_session_from_real_titles(self):
        for title, want in (
                ("FP1", "practice"), ("Free Practice 2", "practice"), ("Practice 3", "practice"),
                ("Spanish Grand Prix Practice 3", "practice"), ("Crypto.com Miami Grand Prix Practice 1", "practice"),
                ("Indianapolis 500 Warm-up", "practice"), ("Warm Up", "practice"),
                ("Sprint Shootout", "sprint"), ("Sprint Qualifying", "sprint"), ("Sprint", "sprint"),
                ("Abu Dhabi Sprint Race", "sprint"), ("Crypto.com Miami Grand Prix Sprint Shootout", "sprint"),
                ("Qualifying", "qualifying"), ("Spanish Grand Prix Qualifying", "qualifying"),
                ("Cup Series Qualifying", "qualifying"), ("Daytona 500 Qual", "qualifying"),
                ("Race", "race"), ("Grand Prix", "race"), ("Abu Dhabi Grand Prix", "race"),
                ("Etihad Airways Abu Dhabi Grand Prix Race", "race"), ("Daytona 500", "race"),
                ("Motul Hungarian Round Race 1", "race"), ("Quality Stores 200", "race"),
                ("Knoxville Nationals Sprint Cars", "race")):
            self.assertEqual(guide.session(dict(game("g", 0, sport="Motorsport", teams=()), title=title)), want, title)

    def test_none_for_another_sport_or_no_title(self):
        self.assertIsNone(guide.session(dict(game("g", 0), title="Sprint Qualifying")))
        self.assertIsNone(guide.session(dict(game("g", 0, sport="Motorsport"), title="")))
        self.assertIsNone(guide.session({"sport": "Motorsport"}))


class GuideTest(unittest.TestCase):
    def test_league_and_team_follows(self):
        games = [game("g1", NOW + 2 * H), game("g2", NOW + 3 * H, league="l/cup", teams=("t/a", "t/c")),
                 game("g3", NOW + 4 * H, league="l/other", teams=("t/x", "t/y"))]
        plan = guide.plan(games, cfg(("league", "l/epl"), ("team", "t/a")), NOW)
        self.assertEqual(set(plan), {"g1", "g2"})
        self.assertEqual(plan["g1"], {"state": "in_guide", "channel": 6000, "from": NOW - 22 * H, "by": "team"})
        self.assertEqual(plan["g2"]["by"], "team")
        self.assertEqual(guide.plan(games, cfg(("league", "l/epl")), NOW)["g1"]["by"], "league")

    def test_a_motorsport_league_is_followed_for_its_picked_sessions_only(self):
        def f1(key, start, title, **more):
            return dict(game(key, start, league="l/f1", teams=(), sport="Motorsport", **more), title=title)

        games = [f1("fp1", NOW + 2 * H, "Miami Grand Prix Practice 1"),
                 f1("ss", NOW + 6 * H, "Miami Grand Prix Sprint Shootout"),
                 f1("quali", NOW + 26 * H, "Miami Grand Prix Qualifying"), f1("race", NOW + 47 * H, "Miami Grand Prix"),
                 game("g1", NOW + 2 * H)]

        def follow(picked=None):
            c = cfg(("league", "l/f1"), ("league", "l/epl"))
            if picked is not None:
                c["sports"]["guide"][0]["sessions"] = picked
            return c

        self.assertEqual(set(guide.plan(games, follow(), NOW)), {"fp1", "ss", "quali", "race", "g1"})
        plan = guide.plan(games, follow(["qualifying", "race"]), NOW)
        self.assertEqual(set(plan), {"quali", "race", "g1"})          # the soccer league is not filtered
        self.assertEqual(plan["g1"]["channel"], 6000)                 # practice holds no number
        self.assertEqual(guide.counter(games, plan, NOW), {"used": 1, "limit": 100})
        self.assertEqual(guide.counter(games, guide.plan(games, follow(), NOW), NOW, follow()), {"used": 2, "limit": 100})
        self.assertEqual(set(guide.plan(games, follow([]), NOW)), {"g1"})
        # a team follow is whole, whatever the league's filter
        teams = [dict(f1("fp1", NOW + 2 * H, "Practice 1"), teams=[{"key": "t/a", "name": "A"}])]
        c = follow(["race"])
        c["sports"]["guide"].append({"kind": "team", "key": "t/a"})
        self.assertEqual(guide.plan(teams, c, NOW)["fp1"]["by"], "team")

    def test_the_cap_counts_only_the_sessions_picked(self):
        f1 = [dict(game("p%d" % i, NOW + 2 * H, league="l/f1", teams=(), sport="Motorsport"), title="Practice %d" % i)
              for i in range(60)]
        f1 += [dict(game("r%d" % i, NOW + 3 * H, league="l/f1", teams=(), sport="Motorsport"), title="Race %d" % i)
               for i in range(60)]
        every, races = cfg(("league", "l/f1")), cfg(("league", "l/f1"))
        races["sports"]["guide"][0]["sessions"] = ["race"]
        self.assertEqual(guide.check(f1, cfg(), every, NOW)[2], 120)
        self.assertIsNone(guide.check(f1, cfg(), races, NOW))
        self.assertEqual(guide.check(f1, races, every, NOW)[2], 120)      # picking practice again is a change that adds
        self.assertIsNone(guide.check(f1, every, races, NOW))

    def test_an_untimed_game_gets_no_channel_and_says_why(self):
        noon = NOW + 18 * H     # Dec 12, 12:00 UTC: a date without a time
        f2 = dict(game("f2", noon, league="l/f2", teams=(), sport="Motorsport"), title="Sprint Race", timed=False)
        race = dict(game("race", noon + 26 * H, league="l/f2", teams=(), sport="Motorsport"), title="Feature Race",
                    timed=True)
        c = cfg(("league", "l/f2"))
        plan = guide.plan([f2, race], c, NOW)
        self.assertEqual(plan["f2"], {"state": "no_time", "channel": None, "from": None, "by": "league"})
        self.assertEqual(plan["race"]["channel"], 6000)
        self.assertEqual(guide.counter([f2, race], plan, noon, c), {"used": 0, "limit": 100})
        self.assertEqual(guide.counter([f2, race], plan, noon + 3 * H, c), {"used": 0, "limit": 100})
        self.assertEqual(guide.counter([f2, race], plan, noon + 24 * H, c), {"used": 1, "limit": 100})  # the race's day
        self.assertNotIn("f2", guide.chosen([f2, race], c, NOW))
        self.assertIn("f2", guide.plan([f2], c, noon + 24 * H - 1))
        self.assertEqual(guide.plan([f2], c, noon + 24 * H), {})
        c["sports"]["guide"][0]["sessions"] = ["race"]      # a session not picked is not listed at all
        self.assertEqual(set(guide.plan([f2, race], c, NOW)), {"race"})

    def test_one_game_in_the_guide_on_its_own(self):
        from unittest import mock
        from app.sports import index
        games = [game("g1", NOW + 2 * H, league="l/other", teams=("t/x", "t/y")), game("g2", NOW + 3 * H),
                 dict(game("fp", NOW + 4 * H, league="l/f1", teams=(), sport="Motorsport"), title="Practice 1")]
        c = cfg(("game", "g1"), ("league", "l/epl"), ("game", "g2"), ("game", "fp"), ("league", "l/f1"))
        c["sports"]["guide"][4]["sessions"] = ["race"]
        plan = guide.plan(games, c, NOW)
        # a pick alone is by "game"; a game its league also follows is by the league; a session left out still records
        self.assertEqual({k: p["by"] for k, p in plan.items()}, {"g1": "game", "g2": "league", "fp": "game"})
        # the 409 check counts a pick like any other game
        many = [game("l%02d" % i, NOW + 30 * H + i * 60, teams=("t/x%d" % i, "t/y%d" % i)) for i in range(100)]
        late = game("late", NOW + 31 * H, league="l/other", teams=("t/p", "t/q"))
        self.assertEqual(guide.check(many + [late], cfg(("league", "l/epl")),
                                     cfg(("league", "l/epl"), ("game", "late")), NOW)[2], 101)
        # a game a better source's copy took over is followed under its new key
        with mock.patch.object(index, "renamed", lambda keys: {"justwatch:9": "espn:9"}):
            self.assertEqual(guide.picks(cfg(("game", "justwatch:9"))), {"justwatch:9", "espn:9"})

    def test_a_league_followed_under_a_key_that_merged_away(self):
        from unittest import mock
        from app.sports import index
        c = cfg(("league", "l/old"), ("league", "l/gone"))
        c["sports"]["guide"][0]["sessions"] = ["race"]
        with mock.patch.object(index, "canonical", lambda kind, keys: {"l/old": "l/f1"} if kind == "league" else {}):
            self.assertEqual(guide.follows(c), ({"l/old", "l/gone", "l/f1"}, set()))
            self.assertEqual(guide.sessions(c)["l/f1"], ["race"])
            games = [dict(game("fp", NOW + 2 * H, league="l/f1", teams=(), sport="Motorsport"), title="Practice 1"),
                     dict(game("race", NOW + 3 * H, league="l/f1", teams=(), sport="Motorsport"), title="Grand Prix")]
            self.assertEqual(set(guide.plan(games, c, NOW)), {"race"})
            c["sports"]["guide"].append({"kind": "league", "key": "l/f1"})     # its own entry: every session
            self.assertEqual(set(guide.plan(games, c, NOW)), {"fp", "race"})

    def test_lengths(self):
        self.assertEqual(guide.end(game("g", 0)), 3 * H)                                   # 2 h + overtime
        self.assertEqual(guide.end(game("g", 0, sport="American Football")), int(4.5 * H))
        self.assertEqual(guide.end(game("g", 0, sport="Hockey")), 4 * H)                   # GENERIC_HOURS
        self.assertEqual(guide.end(game("g", 0, sport="Tennis")), 13 * H)
        self.assertEqual(guide.end(game("g", 0, stop=5 * H)), 6 * H)
        t20 = dict(game("g", 0, sport="Cricket"), title="India v Australia, 1st T20I")
        self.assertEqual(guide.end(t20), 5 * H)
        self.assertEqual(guide.end(game("g", 0, sport="Cricket")), 9 * H)

    def test_whole_card_ends_four_hours_after_the_main_broadcast(self):
        card = dict(game("fight", NOW, league="l/box", teams=(), sport="Combat"), title="Devin Haney vs Liam Paro")
        self.assertEqual(guide.end(card), NOW + 7 * H)    # no main broadcast found
        timed = dict(card, main_start=NOW + 2 * H + 1800)
        self.assertEqual(guide.end(timed), NOW + 6 * H + 1800)
        self.assertEqual(guide.end(dict(card, main_start=NOW + 4 * H)), NOW + 8 * H)
        self.assertEqual(guide.end(dict(timed, title="UFC 334 Main Card")), NOW + 4 * H)
        self.assertEqual(guide.end(dict(timed, final=True)), NOW + 3 * H)
        self.assertEqual(guide.end(dict(timed, stop=NOW + 2 * H)), NOW + 3 * H)
        self.assertEqual(guide.end(dict(timed, timed=False)), NOW + 4 * H)
        self.assertEqual(guide.end(dict(card, teams=game("g", NOW)["teams"])), NOW + 4 * H)
        for part in ("Early Prelims", "Preliminaries", "Undercard", "Main Card", "Multiview", "Weigh-ins"):
            self.assertEqual(guide.end(dict(card, title="UFC 334: " + part)), NOW + 4 * H, part)

    def test_a_whole_card_estimate_does_not_pull_in_later_unrelated_parts(self):
        card = game("fight", NOW, league="l/box", teams=(), sport="Combat")
        parts = [dict(card, key="pre", title="North Hall Prelims"),
                 dict(card, start=NOW + H, title="North Hall"),
                 dict(card, key="other", start=NOW + 6 * H, title="South Hall Main Card")]
        self.assertEqual(guide.cards(parts), {"pre": "pre", "fight": "pre"})

    def test_only_an_open_card_uses_a_valid_broadcast_stop_without_overtime(self):
        card = dict(game("fight", NOW, teams=(), sport="Combat"), title="UFC 334", main_start=NOW + 2 * H,
                    guide_stop=NOW + 3 * H + 23)
        for title in ("UFC 334", "UFC 334: Main Card"):
            for stop in (NOW + 3 * H + 23, NOW + 13 * H):
                g = dict(card, title=title, guide_stop=stop)
                self.assertEqual(guide.estimated_card_end(g), stop)
                self.assertEqual(guide.end(g), stop)
        for stop in (NOW - H, NOW, NOW + 2 * H, "later", True, float("inf")):
            self.assertEqual(guide.end(dict(card, guide_stop=stop)), NOW + 6 * H)
        for changes in (dict(title="UFC 334: Prelims"), dict(stop=NOW + H), dict(final=True),
                        dict(timed=False), dict(teams=game("g", NOW)["teams"]), dict(sport="Tennis")):
            g = dict(card, **changes)
            self.assertEqual(guide.end(g), guide.base_end(g))

    def test_a_standalone_pre_show_releases_its_channel_at_the_ordinary_end(self):
        card = game("show", NOW, league="l/aew", teams=(), sport="Combat")
        for part in ("Buy-In", "Pre-Show", "Preview", "Analysis", "Post Show"):
            show = dict(card, title="AEW Worlds End: " + part)
            self.assertEqual(guide.end(show), guide.base_end(show), part)
            self.assertEqual(guide.plan([show], cfg(("league", "l/aew")), NOW + 6 * H), {}, part)

    def test_a_final_game_ends_without_the_overtime_and_never_sooner(self):
        g = dict(game("g", NOW - H), final=True)                    # football: expected end NOW + 1 h, + 1 h overtime
        self.assertEqual((guide.end(g), guide.end(game("g", NOW - H))), (NOW + H, NOW + 2 * H))
        c = cfg(("league", "l/epl"))
        self.assertIn("g", guide.plan([g], c, NOW + H - 1))         # final early: kept to the expected end
        self.assertEqual(guide.plan([g], c, NOW + H), {})           # then gone at the next plan
        self.assertIn("g", guide.plan([game("g", NOW - H)], c, NOW + 2 * H - 1))    # no status: unchanged
        self.assertEqual(guide.end(dict(game("g", 0, stop=5 * H), final=True)), 5 * H)
        # a card ends early only when every part is final
        ufc = [dict(game(k, s, league="l/ufc", teams=(), sport="Combat"), title=t, final=f) for k, s, t, f in (
            ("pre", NOW, "UFC 334: Prelims", True), ("main", NOW + 2 * H, "UFC 334: Main Card", False))]
        self.assertIn("main", guide.plan(ufc, cfg(("league", "l/ufc")), NOW + 5 * H + 1))
        ufc[1]["final"] = True
        self.assertEqual(guide.plan(ufc, cfg(("league", "l/ufc")), NOW + 5 * H + 1), {})

    def test_new_numbers_follow_display_labels_then_start_without_moving_existing_games(self):
        names = {"jets": "National Football League", "heat": "National Basketball Association",
                 "rams": "NFL", "cup": "English Premier League", "fight": "Boxing", "ice": "NHL"}
        games = [dict(game(k, NOW + i * H), league={"name": name}) for i, (k, name) in enumerate(names.items())]
        follows = cfg(("league", "l/epl"))
        def order(rows, held):
            plan = guide.plan(rows, follows, NOW, held=held)
            self.assertEqual(len({p["channel"] for p in plan.values()}), len(rows))
            for k, n in held.items():
                self.assertEqual(plan[k]["channel"], n)
            return sorted(plan, key=lambda k: plan[k]["channel"])
        expected = ["fight", "cup", "heat", "jets", "rams", "ice"]
        self.assertEqual(order(games, {}), expected)
        self.assertEqual(order(games, {"cup": 6040, "ice": 6250}), expected)
        self.assertEqual(order(games, {"ice": 6000, "fight": 6001})[2:], expected[1:-1])

    def test_held_group_stays_together_when_another_league_joins(self):
        rows = [dict(game(str(i), NOW + i * H), league={"name": name})
                for i, name in enumerate(["EPL", "NBA", "NFL", "NFL"])]
        plan = guide.plan(rows, cfg(("league", "l/epl")), NOW, held={"2": 6125})
        self.assertEqual(plan["3"]["channel"], 6126)

    def test_numbers_reused_after_expiry_and_no_source(self):
        games = [game("g1", NOW + 2 * H), game("g2", NOW + 2 * H, sources=False),
                 game("g3", NOW + 28 * H),      # from NOW + 4 h: g1 and g2 still hold theirs
                 game("g4", NOW + 50 * H),      # still overlaps g3, so it follows g3 despite the free lower numbers
                 game("g5", NOW + 82 * H),      # all earlier windows have expired, 6000 is free again
                 game("ended", NOW - 4 * H)]
        plan = guide.plan(games, cfg(("league", "l/epl")), NOW)
        self.assertEqual({k: (v["state"], v["channel"]) for k, v in plan.items()},
                         {"g1": ("in_guide", 6000), "g2": ("no_source", 6001), "g3": ("in_guide", 6002),
                          "g4": ("in_guide", 6003), "g5": ("in_guide", 6000)})
        self.assertEqual(guide.counter(games, plan, NOW), {"used": 2, "limit": 100})

    def test_counter_counts_todays_games(self):
        games = [game("live", NOW - H), game("soon", NOW + 23 * H), game("later", NOW + 25 * H),
                 game("ended", NOW - 4 * H)]
        c = cfg(("league", "l/epl"))
        plan = guide.plan(games, c, NOW)
        self.assertEqual(guide.counter(games, plan, NOW, c), {"used": 1, "limit": 100})     # live only, Fri
        self.assertEqual(guide.counter(games, plan, NOW + 18 * H, c), {"used": 2, "limit": 100})  # Sat games
        self.assertEqual(guide.counter(games, plan, NOW + 48 * H, c), {"used": 0, "limit": 100})

    def test_overflow_team_then_start_then_provider(self):
        # 101 games on Sunday: 100 fit. A held game keeps its place, then team before league.
        games = [game("l%02d" % i, NOW + 31 * H, teams=("t/x%d" % i, "t/y%d" % i),
                      provider="p2" if i == 1 else "p1") for i in range(99)]
        games += [game("team", NOW + 35 * H, league="l/cup", teams=("t/a", "t/z")),
                  game("held", NOW + 31 * H, league="l/cup2", teams=("t/m", "t/n"))]
        games[0], games[1] = dict(games[0], start=NOW + 31 * H), dict(games[1], start=NOW + 31 * H)
        plan = guide.plan(games, cfg(("league", "l/epl"), ("team", "t/a"), ("league", "l/cup2")), NOW)
        lost = sorted(k for k, v in plan.items() if v["state"] == "over_limit")
        # l00 and l01 start together, last of the league games; l01's provider comes second
        self.assertEqual(lost, ["l01"])
        self.assertIsNone(plan["l01"]["channel"])
        self.assertEqual(plan["team"]["state"], "in_guide")
        self.assertEqual(plan["held"]["state"], "in_guide")
        self.assertEqual(len({v["channel"] for v in plan.values() if v["channel"]}), 100)

    def test_check_refuses_only_what_adds_over_the_cap(self):
        sat = NOW + 7 * 24 * H + 18 * H    # Sat Dec 19, 2026 12:00 UTC
        games = [game("l%02d" % i, sat + i * 60, teams=("t/x%d" % i, "t/y%d" % i)) for i in range(98)]
        games += [game("c1", sat + 3 * H, league="l/cup", teams=("t/a", "t/x1")),
                  game("c2", sat + 5 * H, league="l/cup", teams=("t/b", "t/c")),
                  game("c3", sat + 6 * H, league="l/cup", teams=("t/d", "t/e")),
                  game("far", sat + 60 * H, league="l/far", teams=("t/f", "t/g"))]
        old = cfg(("league", "l/epl"))
        self.assertIsNone(guide.check(games, old, cfg(("league", "l/epl"), ("team", "t/b")), NOW))
        window = guide.check(games, old, cfg(("league", "l/epl"), ("league", "l/cup")), NOW)
        # Saturday has 101 chosen game channels: its local day is the window
        self.assertEqual(window, (sat - 12 * H, sat + 12 * H, 101))
        self.assertTrue(guide.message(window, zoneinfo.ZoneInfo("UTC")).startswith(
            "Saturday 00:00 to Sunday 00:00 would have 101 game channels. coax allows 100 a day"))
        # a window already over (a reschedule) never blocks a follow elsewhere, or one that adds nothing
        over = cfg(("league", "l/epl"), ("league", "l/cup"))
        self.assertIsNone(guide.check(games, over, cfg(("league", "l/epl"), ("league", "l/cup"),
                                                        ("league", "l/far")), NOW))
        self.assertIsNone(guide.check(games, over, cfg(("league", "l/epl"), ("league", "l/cup"),
                                                        ("team", "t/a")), NOW))
        # no source counts too
        bare = [dict(g, sources=[]) for g in games]
        self.assertEqual(guide.check(bare, old, cfg(("league", "l/epl"), ("league", "l/cup")), NOW)[2], 101)

    def test_the_cap_counts_a_calendar_day_and_resets_at_midnight(self):
        # 60 games under way today and 60 later today: 120 channels on one local day, over the daily cap
        live = [game("a%02d" % i, NOW - H + i, teams=("t/x%d" % i, "t/y%d" % i)) for i in range(60)]
        soon = [game("b%02d" % i, NOW + 3 * H + i, league="l/cup", teams=("t/p%d" % i, "t/q%d" % i)) for i in range(60)]
        both = cfg(("league", "l/epl"), ("league", "l/cup"))
        day_start = NOW - 18 * H     # Friday 00:00 UTC
        self.assertEqual(guide.check(live + soon, cfg(("league", "l/epl")), both, NOW),
                         (day_start, day_start + 24 * H, 120))
        plan = guide.plan(live + soon, both, NOW)
        self.assertEqual(sorted(k for k, v in plan.items() if v["state"] == "over_limit"), ["b%02d" % i for i in range(40, 60)])
        self.assertEqual(guide.counter(live + soon, plan, NOW, both), {"used": 100, "limit": 100})
        # same games on the next local day fit: each day has its own quota
        tomorrow = [dict(g, start=g["start"] + 24 * H) for g in live + soon]
        start, stop, count = guide.check(tomorrow, cfg(("league", "l/epl")), both, NOW)
        self.assertEqual((start, stop, count), (day_start + 24 * H, day_start + 48 * H, 120))
        fit = cfg(("league", "l/epl"), ("league", "l/cup"))
        fit["sports"]["game_limit"] = 120
        self.assertIsNone(guide.check(live + soon, cfg(("league", "l/epl")), fit, NOW))
        # the local day follows coax's Settings time zone, not UTC
        east = cfg(("league", "l/epl"))
        east["timezone"] = "America/New_York"
        evening = [game("p1", NOW + 2 * H), game("p2", NOW + 8 * H), game("p3", NOW + 10 * H),
                   game("p4", NOW + 12 * H)]
        # NOW is 13:00 EST: +2, +8 and +10 h are Friday in New York; +12 h is Saturday 01:00 EST
        east["sports"]["game_limit"] = 2
        plan = guide.plan(evening, east, NOW)
        self.assertEqual([k for k, v in plan.items() if v["state"] == "over_limit"], ["p3"])
        self.assertIsNotNone(plan["p4"]["channel"])            # Saturday resets: it fits with Friday full
        east["sports"]["game_limit"] = 3
        plan = guide.plan(evening, east, NOW)
        self.assertNotIn("over_limit", [v["state"] for v in plan.values()])
        self.assertEqual(guide.counter(evening, plan, NOW, east), {"used": 3, "limit": 3})

    def test_later_kickoffs_do_not_reverse_in_a_gap_before_a_held_league(self):
        rows = [dict(game(str(i), NOW + i * H), league={"name": name})
                for i, name in enumerate(["EPL", "NFL", "NFL", "NFL", "NHL"])]
        plan = guide.plan(rows, cfg(("league", "l/epl")), NOW, held={"4": 6084})
        numbers = [plan[g["key"]]["channel"] for g in rows]
        self.assertEqual(numbers, sorted(set(numbers)))
        self.assertEqual(numbers[-1], 6084)

    def test_new_kickoffs_remain_ordered_when_another_league_stops_overlapping(self):
        rows = [dict(game("held", NOW - 2 * H, stop=NOW + H), league={"name": "EPL"}),
                dict(game("first", NOW + 24 * H), league={"name": "NFL"}),
                dict(game("second", NOW + 32 * H), league={"name": "NFL"})]
        plan = guide.plan(rows, cfg(("league", "l/epl")), NOW, held={"held": 6200})
        numbers = [plan[g["key"]]["channel"] for g in rows]
        self.assertEqual(numbers[0], 6200)          # held: it keeps its number
        self.assertGreater(numbers[1], 6200)        # the next league's block starts above it...
        self.assertLess(numbers[1], numbers[2])     # ...and its own kickoffs stay in order

    def test_held_numbers_never_move(self):
        # late holds 6000 (stored); a team follow brings in an earlier game already in its window: it takes 6001
        games = [game("late", NOW + 10 * H), game("early", NOW + 2 * H, league="l/cup", teams=("t/a", "t/z"))]
        follows = cfg(("league", "l/epl"), ("team", "t/a"))
        self.assertEqual(guide.plan(games, follows, NOW)["early"]["channel"], 6000)     # unheld: by start
        plan = guide.plan(games, follows, NOW, held={"late": 6000})
        self.assertEqual((plan["late"]["channel"], plan["early"]["channel"]), (6000, 6001))

    def test_game_limit_comes_from_config(self):
        games = [game("g%d" % i, NOW + 2 * H + i * 60, teams=("t/x%d" % i, "t/y%d" % i)) for i in range(3)]
        c = cfg(("league", "l/epl"))
        c["sports"]["game_limit"] = 2
        plan = guide.plan(games, c, NOW)
        self.assertEqual([k for k, v in plan.items() if v["state"] == "over_limit"], ["g2"])
        self.assertEqual(guide.counter(games, plan, NOW, c), {"used": 2, "limit": 2})
        window = guide.check(games, cfg(), c, NOW)
        self.assertEqual(window, (NOW - 18 * H, NOW + 6 * H, 3))
        self.assertIn("coax allows 2 a day", guide.message(window, zoneinfo.ZoneInfo("UTC"), c))
        # 3 games on Friday and 3 on Saturday: only the last of each day is refused
        two_days = games + [dict(g, key="h%d" % i, start=g["start"] + 24 * H) for i, g in enumerate(games)]
        plan = guide.plan(two_days, c, NOW)
        self.assertEqual(sorted(k for k, v in plan.items() if v["state"] == "over_limit"), ["g2", "h2"])

    def test_held_game_is_never_over_the_cap(self):
        games = [game("l%02d" % i, NOW + 2 * H + i * 60, teams=("t/x%d" % i, "t/y%d" % i)) for i in range(101)]
        plan = guide.plan(games, cfg(("league", "l/epl")), NOW, held={"l100": 6123})
        self.assertEqual(plan["l100"], {"state": "in_guide", "channel": 6123, "from": NOW - 22 * H + 100 * 60,
                                        "by": "league"})
        self.assertEqual([k for k, v in plan.items() if v["state"] == "over_limit"], ["l99"])

    def test_a_fight_card_keeps_its_first_part_until_the_card_is_over(self):
        # Once the prelims' own end passed the card was its main card alone: renamed, its start moved, mid-event.
        card = [dict(game(k, NOW + h * H, league="l/ufc", teams=(), sport="Combat", sources=True), stop=NOW + (h + 2) * H,
                     title="UFC 334: %s" % part) for k, h, part in (("prelims", 0, "Prelims"), ("main", 2, "Main Card"))]
        during = NOW + 2 * H + guide.OVERTIME + 60          # the prelims are over, the main card is on
        self.assertEqual(set(guide.chosen(card, cfg(("league", "l/ufc")), during)), {"prelims", "main"})
        self.assertEqual({v.get("card") for v in guide.plan(card, cfg(("league", "l/ufc")), during).values()}, {"prelims"})
        self.assertEqual(guide.chosen(card, cfg(("league", "l/ufc")), NOW + 4 * H + guide.OVERTIME + 60), {})

    def test_fight_card_is_one_channel_counted_once(self):
        card = [dict(game(k, NOW + h * H, league="l/ufc", teams=(), sport="Combat", sources=(k == "main")),
                     title="UFC 334: %s" % part)
                for k, h, part in (("early", 2, "Early Prelims"), ("prelims", 4, "Prelims"), ("main", 6, "Main Card"))]
        other = dict(game("other", NOW + 30 * H, league="l/ufc", teams=(), sport="Combat"), title="UFC 335")
        self.assertEqual(guide.cards(card + [other]), {"early": "early", "prelims": "early", "main": "early"})
        plan = guide.plan(card + [other], cfg(("league", "l/ufc")), NOW)
        self.assertEqual({k: (v["state"], v["channel"], v.get("card")) for k, v in plan.items()},
                         {"early": ("in_guide", 6000, "early"), "prelims": ("in_guide", 6000, "early"),
                          "main": ("in_guide", 6000, "early"), "other": ("in_guide", 6001, None)})
        self.assertEqual(guide.counter(card + [other], plan, NOW)["used"], 1)
        # two numbered cards overlapping (UFC 334 prelims still on as UFC 335's main card starts) stay
        # separate channels: the overlap join never crosses event numbers (CodeRabbit review, PR #42)
        clash = [dict(game("a334", NOW + 2 * H, league="l/ufc", teams=(), sport="Combat"), title="UFC 334: Prelims"),
                 dict(game("b335", NOW + 3 * H, league="l/ufc", teams=(), sport="Combat"), title="UFC 335: Main Card")]
        self.assertEqual(guide.cards(clash), {})
        # two boxing nights of one league, 2 h apart, are two channels: overlap alone never makes a card
        nights = [dict(game(k, NOW + h * H, league="l/box", teams=(), sport="Combat"), title=t)
                  for k, h, t in (("b1", 2, "Canelo vs Crawford"), ("b2", 4, "Joshua vs Fury"))]
        self.assertEqual(guide.cards(nights), {})
        self.assertEqual({v["channel"] for v in guide.plan(nights, cfg(("league", "l/box")), NOW).values()},
                         {6000, 6001})
        # held by any part: the card keeps that number
        self.assertEqual(guide.plan(card, cfg(("league", "l/ufc")), NOW, held={"main": 6007})["early"]["channel"], 6007)
        # 99 games and the card's three parts are 100 game channels: not over the cap
        many = [game("l%02d" % i, NOW + 3 * H + i * 60, teams=("t/x%d" % i, "t/y%d" % i)) for i in range(99)]
        self.assertIsNone(guide.check(many + card, cfg(("league", "l/epl")),
                                      cfg(("league", "l/epl"), ("league", "l/ufc")), NOW))


if __name__ == "__main__":
    unittest.main()
