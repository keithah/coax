"""app.sports.guide: which followed games get a game channel, their numbers, the 50 cap and its overflow."""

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
    return {"sports": {"guide": [{"kind": k, "key": v} for k, v in entries]},
            "providers": [{"id": p} for p in providers]}


class GuideTest(unittest.TestCase):
    def test_league_and_team_follows(self):
        games = [game("g1", NOW + 2 * H), game("g2", NOW + 3 * H, league="l/cup", teams=("t/a", "t/c")),
                 game("g3", NOW + 4 * H, league="l/other", teams=("t/x", "t/y"))]
        plan = guide.plan(games, cfg(("league", "l/epl"), ("team", "t/a")), NOW)
        self.assertEqual(set(plan), {"g1", "g2"})
        self.assertEqual(plan["g1"], {"state": "in_guide", "channel": 6000, "from": NOW - 22 * H, "by": "team"})
        self.assertEqual(plan["g2"]["by"], "team")
        self.assertEqual(guide.plan(games, cfg(("league", "l/epl")), NOW)["g1"]["by"], "league")

    def test_lengths(self):
        self.assertEqual(guide.end(game("g", 0)), 3 * H)                                   # 2 h + overtime
        self.assertEqual(guide.end(game("g", 0, sport="American Football")), int(4.5 * H))
        self.assertEqual(guide.end(game("g", 0, sport="Hockey")), 4 * H)                   # GENERIC_HOURS
        self.assertEqual(guide.end(game("g", 0, sport="Tennis")), 13 * H)
        self.assertEqual(guide.end(game("g", 0, stop=5 * H)), 6 * H)
        t20 = dict(game("g", 0, sport="Cricket"), title="India v Australia, 1st T20I")
        self.assertEqual(guide.end(t20), 5 * H)
        self.assertEqual(guide.end(game("g", 0, sport="Cricket")), 9 * H)

    def test_numbers_lowest_free_and_no_source(self):
        games = [game("g1", NOW + 2 * H), game("g2", NOW + 2 * H, sources=False),
                 game("g3", NOW + 28 * H),      # from NOW + 4 h: g1 and g2 still hold theirs
                 game("g4", NOW + 50 * H),      # from NOW + 26 h: g1 and g2 are over, 6000 is free again
                 game("ended", NOW - 4 * H)]
        plan = guide.plan(games, cfg(("league", "l/epl")), NOW)
        self.assertEqual({k: (v["state"], v["channel"]) for k, v in plan.items()},
                         {"g1": ("in_guide", 6000), "g2": ("no_source", 6001), "g3": ("in_guide", 6002),
                          "g4": ("in_guide", 6000)})
        self.assertEqual(guide.counter(games, plan, NOW), {"used": 2, "limit": 50})

    def test_overflow_team_then_start_then_provider(self):
        # 51 games tomorrow: 50 fit. A held game (in its window) keeps its place, then team before league.
        games = [game("l%02d" % i, NOW + 30 * H + i * 60, teams=("t/x%d" % i, "t/y%d" % i),
                      provider="p2" if i == 1 else "p1") for i in range(49)]
        games += [game("team", NOW + 40 * H, league="l/cup", teams=("t/a", "t/z")),
                  game("held", NOW + 20 * H, league="l/cup2", teams=("t/m", "t/n"))]
        games[0], games[1] = dict(games[0], start=NOW + 31 * H), dict(games[1], start=NOW + 31 * H)
        plan = guide.plan(games, cfg(("league", "l/epl"), ("team", "t/a"), ("league", "l/cup2")), NOW)
        lost = sorted(k for k, v in plan.items() if v["state"] == "over_limit")
        # l00 and l01 start together, last of the league games; l01's provider comes second
        self.assertEqual(lost, ["l01"])
        self.assertIsNone(plan["l01"]["channel"])
        self.assertEqual(plan["team"]["state"], "in_guide")
        self.assertEqual(plan["held"]["state"], "in_guide")
        self.assertEqual(len({v["channel"] for v in plan.values() if v["channel"]}), 50)

    def test_check_refuses_only_what_adds_over_the_cap(self):
        sat = NOW + 7 * 24 * H + 18 * H    # Sat Dec 19, 2026 12:00 UTC
        games = [game("l%02d" % i, sat + i * 60, teams=("t/x%d" % i, "t/y%d" % i)) for i in range(48)]
        games += [game("c1", sat + 3 * H, league="l/cup", teams=("t/a", "t/x1")),
                  game("c2", sat + 5 * H, league="l/cup", teams=("t/b", "t/c")),
                  game("c3", sat + 6 * H, league="l/cup", teams=("t/d", "t/e")),
                  game("far", sat + 60 * H, league="l/far", teams=("t/f", "t/g"))]
        old = cfg(("league", "l/epl"))
        self.assertIsNone(guide.check(games, old, cfg(("league", "l/epl"), ("team", "t/b")), NOW))
        window = guide.check(games, old, cfg(("league", "l/epl"), ("league", "l/cup")), NOW)
        self.assertEqual(window, (sat, sat + 24 * H, 51))
        self.assertEqual(guide.message(window, zoneinfo.ZoneInfo("UTC"))[:59],
                         "Saturday 12:00 to Sunday 12:00 would have 51 game channels.")
        # a window already over (a reschedule) never blocks a follow elsewhere, or one that adds nothing
        over = cfg(("league", "l/epl"), ("league", "l/cup"))
        self.assertIsNone(guide.check(games, over, cfg(("league", "l/epl"), ("league", "l/cup"),
                                                        ("league", "l/far")), NOW))
        self.assertIsNone(guide.check(games, over, cfg(("league", "l/epl"), ("league", "l/cup"),
                                                        ("team", "t/a")), NOW))
        # no source counts too
        bare = [dict(g, sources=[]) for g in games]
        self.assertEqual(guide.check(bare, old, cfg(("league", "l/epl"), ("league", "l/cup")), NOW)[2], 51)


if __name__ == "__main__":
    unittest.main()
