import datetime
import unittest
from unittest import mock

from app.guide import events


NOW = datetime.datetime(2026, 12, 9, 18, 0, tzinfo=datetime.timezone.utc)   # the names say "9 Dec"


def slots(label, n, said):
    return ["%s %02d: %s" % (label, i, said[i - 1] if i <= len(said) else "NO EVENT") for i in range(1, n + 1)]


class SuggestGroupTest(unittest.TestCase):
    def suggest(self, group, names, labels=()):
        with mock.patch.object(events, "slot_labels", return_value=frozenset(labels)):
            return events.suggest_group("p1", group, names, now=NOW)

    def test_slot_names_with_a_stated_zone(self):
        got = self.suggest("USA | Raccoon+", slots("Raccoon+", 8, ["Otters vs. Badgers @ 9 Dec 08:15 PM ET",
                                                                 "Cat Courtroom Live @ 9 Dec 10:00 PM ET"]))
        self.assertEqual((got["kind"], got["zone"]), ("slots", "America/New_York"))
        got = self.suggest("UK | MAX Sports Event", slots("MAX UK", 8, ["A v B @ 9 Dec 08:15 PM London"]))
        self.assertEqual(got["zone"], "Europe/London")

    def test_london_team_is_not_a_stated_zone(self):
        got = self.suggest("Events", slots("Events", 8, ["7pm London Knights vs. Sarnia Sting"]))
        self.assertEqual(got["zone"], "")

    def test_a_bare_time_never_gets_a_zone(self):
        got = self.suggest("Live Pay-Per View", ["LIVE EVENT %02d - %s" % (i, "1:30pm Huni v TKV" if i < 3 else "")
                                                 for i in range(1, 9)], labels={"live event"})
        self.assertEqual((got["kind"], got["zone"]), ("slots", ""))

    def test_a_zone_word_in_the_label_is_not_the_names_zone(self):
        got = self.suggest("UK | Raccoon Events", slots("Raccoon UK", 8, ["Otters vs. Badgers @ 9 Dec 03:00 PM",
                                                                        "Cats vs. Dogs @ 9 Dec 05:00 PM"]))
        self.assertEqual((got["kind"], got["zone"]), ("slots", ""))

    def test_a_zone_word_after_a_word_ending_in_am_is_not_a_zone(self):
        for label in ("Birmingham UK",):
            got = self.suggest("UK | Raccoon Events", slots(label, 8, ["Otters vs. Badgers @ 9 Dec 03:00 PM",
                                                                       "Cats vs. Dogs @ 9 Dec 05:00 PM"]))
            self.assertEqual((got["kind"], got["zone"]), ("slots", ""), label)
        got = self.suggest("Raccoon Events", slots("Raccoon", 8, ["Otters vs. Badgers @ 9 Dec 19:30 CET",
                                                                  "Cats vs. Dogs @ 9 Dec 21:00 CET"]))
        self.assertEqual(got["zone"], "Europe/Berlin")

    def test_ordinary_and_numbered_channels_are_not_suggested(self):
        self.assertIsNone(self.suggest("US| NEWS", ["CNN HD", "FOX News", "MSNBC", "Raccoon Network HD", "Newsmax"]))
        # numbered channels and nothing else: no name says an event or that nothing is on
        self.assertIsNone(self.suggest("UK | Sports", ["Sky Sports %d" % i for i in range(1, 10)], labels={"sky sports"}))
        self.assertIsNone(self.suggest("PPV", ["Movie Channel 24/7 %d" % i for i in range(1, 8)]))

    def test_numbered_channels_beside_two_matchups_are_not_slots(self):
        names = slots("Sports", 10, ["Otters vs. Badgers @ 9 Dec 08:15 PM ET", "Cats vs. Dogs @ 9 Dec 10:00 PM ET"]
                      + ["Raccoon Sports Football"] * 8)
        self.assertIsNone(self.suggest("UK | Sports Events", names, labels={"sports"}))

    def test_matchups_with_no_time_count_and_a_country_prefix_is_not_the_zone(self):
        got = self.suggest("PPV", ["PPV %02d: Otters vs Badgers" % i for i in range(1, 5)])
        self.assertEqual((got["kind"], got["zone"]), ("slots", ""))
        got = self.suggest("PPV", ["UK | PPV %02d: Otters vs Badgers @ 8pm ET" % i for i in range(1, 5)])
        self.assertEqual(got["zone"], "America/New_York")

    def test_too_few_streams(self):
        self.assertIsNone(self.suggest("PPV Events", slots("PPV", 3, ["Otters vs. Badgers @ 9 Dec 08:15 PM ET"])))

    def test_team_group_needs_the_league_in_its_name_and_teams_in_the_names(self):
        teams = [{"name": n, "abbreviation": a} for n, a in (("San Francisco 49ers", "SF"), ("Dallas Cowboys", "DAL"),
                                                             ("Seattle Seahawks", "SEA"), ("New York Jets", "NYJ"))]
        names = ["49ers", "Dallas Cowboys", "Seahawks", "NY Jets", "NFL Teams: Raccoons"]
        with mock.patch.object(events, "_league_teams", return_value=teams):
            got = self.suggest("USA | NFL Teams", names)
            self.assertEqual((got["kind"], got["league"]), ("teams", "football/nfl"))
            self.assertIsNone(self.suggest("USA | Locals", names))
        # no team list on disk yet (nothing tagged): ESPN's is read, once
        with mock.patch.object(events, "_league_teams", return_value=None), \
                mock.patch.object(events.Espn, "_load", return_value=teams) as load:
            self.assertEqual(self.suggest("USA | NFL Teams", names)["kind"], "teams")
            load.assert_called_once_with("football/nfl")


if __name__ == "__main__":
    unittest.main()
