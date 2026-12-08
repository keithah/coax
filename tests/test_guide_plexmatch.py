"""Plex station matching: call sign and name propose a station, the shows both list at the same time decide.

Shapes from a measurement against a real provider and Plex's lineups (Dec 8, 2026); the channels and shows are made up.
"""

import unittest

from app.guide import plexmatch

HOUR = 3600
T0 = 1_796_767_200


def shows(*titles, start=T0, length=HOUR):
    return [{"start": start + i * length, "stop": start + (i + 1) * length, "title": title}
            for i, title in enumerate(titles)]


STATIONS = [
    {"id": "k-raccoon", "call_sign": "RACN", "names": ["Raccoon Network"]},
    {"id": "k-raccoon-hd", "call_sign": "RACNHD", "names": ["Raccoon Network HD"]},
    {"id": "k-raccoon-p", "call_sign": "RACNP", "names": ["Raccoon Network (Pacific)"]},
    {"id": "k-court", "call_sign": "CATCRT", "names": ["Cat Courtroom", "Cat Court"]},
    {"id": "k-local", "call_sign": "KRCN-TV", "names": ["KRCN"]},
    {"id": "k-news-ar", "call_sign": "OTTR", "names": ["Otter News (Arabic)"]},
]


class KeysTest(unittest.TestCase):
    def test_a_name_loses_its_country_prefix_quality_words_and_brackets(self):
        for name in ("US: Raccoon Network FHD", "Raccoon Network HD", "raccoon network (Event Only)",
                     "Raccoon Network [4K]", "CA: RACCOON NETWORK SD"):
            self.assertEqual(plexmatch.name_key(name), "raccoonnetwork", name)

    def test_and_is_spelled_either_way(self):
        self.assertEqual(plexmatch.name_key("Crime & Otters"), plexmatch.name_key("Crime and Otters"))

    def test_a_call_sign_loses_its_hd_and_tv_endings(self):
        self.assertEqual(plexmatch.call_key("RACNHD"), "RACN")
        self.assertEqual(plexmatch.call_key("KRCN-TV"), "KRCN")
        self.assertEqual(plexmatch.call_key("krcn-hd"), "KRCN")

    def test_a_short_call_sign_is_left_whole(self):
        self.assertEqual(plexmatch.call_key("TV"), "TV")
        self.assertEqual(plexmatch.call_key("AHD"), "AHD")

    def test_a_title_loses_the_marks_a_provider_adds(self):
        for title in ("Cat Courtroom", "Cat Courtroom  ᴸᶦᵛᵉ", "Cat Courtroom  ᴺᵉʷ",
                      "Cat Courtroom : The Hairball Case", "The Cat Courtroom"):
            self.assertEqual(plexmatch.title_key(title), "catcourtroom", title)


class CandidatesTest(unittest.TestCase):
    def setUp(self):
        self.stations = plexmatch.Stations(STATIONS)

    def test_a_call_sign_finds_its_station_and_the_hd_one(self):
        self.assertEqual(set(self.stations.candidates("anything", "RACNHD")), {"k-raccoon", "k-raccoon-hd"})

    def test_a_name_finds_every_feed_of_that_name(self):
        self.assertEqual(set(self.stations.candidates("US: Raccoon Network FHD")),
                         {"k-raccoon", "k-raccoon-hd", "k-raccoon-p"})

    def test_a_second_name_of_a_station_finds_it(self):
        self.assertEqual(self.stations.candidates("Cat Court HD"), ["k-court"])

    def test_the_call_sign_matches_come_first(self):
        self.assertEqual(self.stations.candidates("Raccoon Network", "KRCN")[0], "k-local")

    def test_nothing_alike_gives_nothing(self):
        self.assertEqual(self.stations.candidates("Judge Whiskers 24/7", "JW247"), [])

    def test_an_empty_name_gives_nothing(self):
        self.assertEqual(self.stations.candidates("", ""), [])
        self.assertEqual(self.stations.candidates("[HD]"), [])

    def test_no_more_than_the_limit(self):
        many = [{"id": "k%d" % i, "call_sign": "", "names": ["Raccoon Network"]} for i in range(20)]
        self.assertEqual(len(plexmatch.Stations(many).candidates("Raccoon Network")), plexmatch.MAX_CANDIDATES)


class ScoreTest(unittest.TestCase):
    def test_the_same_shows_at_the_same_time_score_one(self):
        mine = shows("Cat Courtroom", "Judge Whiskers", "Raccoon Tonight")
        self.assertEqual(plexmatch.score(mine, shows("Cat Courtroom", "Judge Whiskers", "Raccoon Tonight")), 1.0)

    def test_provider_marks_do_not_count_against_it(self):
        mine = shows("Cat Courtroom  ᴸᶦᵛᵉ", "Judge Whiskers : Small Claws", "The Raccoon Tonight")
        self.assertEqual(plexmatch.score(mine, shows("Cat Courtroom", "Judge Whiskers", "Raccoon Tonight")), 1.0)

    def test_the_same_shows_three_hours_later_score_nothing(self):
        mine = shows("Cat Courtroom", "Judge Whiskers", "Raccoon Tonight")
        theirs = shows("Cat Courtroom", "Judge Whiskers", "Raccoon Tonight", start=T0 + 3 * HOUR)
        self.assertEqual(plexmatch.score(mine, theirs), 0.0)

    def test_half_the_airtime_scores_a_half(self):
        mine = shows("Cat Courtroom", "Judge Whiskers")
        self.assertEqual(plexmatch.score(mine, shows("Cat Courtroom", "Teleshopping")), 0.5)

    def test_plex_s_episode_title_counts_as_the_show(self):
        theirs = [dict(p, sub="Cat Courtroom") for p in shows("Movie", "Movie")]
        self.assertEqual(plexmatch.score(shows("Cat Courtroom", "Cat Courtroom"), theirs), 1.0)

    def test_a_longer_title_that_starts_the_same_counts(self):
        self.assertEqual(plexmatch.score(shows("Judge Whiskers", "Judge Whiskers"),
                                         shows("Judge Whiskers: Holiday Special", "Judge Whiskers")), 1.0)

    def test_a_short_title_must_be_equal(self):
        self.assertEqual(plexmatch.score(shows("News", "News"), shows("News Hour", "Newsroom")), 0.0)

    def test_one_block_for_the_whole_day_cannot_be_judged(self):
        mine = [{"start": T0, "stop": T0 + 24 * HOUR, "title": "Raccoon Network"}]
        self.assertIsNone(plexmatch.score(mine, shows("Raccoon Network")))

    def test_a_single_show_cannot_be_judged(self):
        self.assertIsNone(plexmatch.score(shows("Cat Courtroom"), shows("Cat Courtroom")))

    def test_no_shows_cannot_be_judged(self):
        self.assertIsNone(plexmatch.score([], shows("Cat Courtroom", "Judge Whiskers")))


class JudgeTest(unittest.TestCase):
    def test_the_station_with_the_same_shows_is_verified(self):
        mine = shows("Cat Courtroom", "Judge Whiskers", "Raccoon Tonight")
        listings = {"k-raccoon": shows("Cat Courtroom", "Judge Whiskers", "Raccoon Tonight"),
                    "k-raccoon-p": shows("Otter Hour", "Cat Courtroom", "Judge Whiskers")}
        self.assertEqual(plexmatch.judge(mine, ["k-raccoon-p", "k-raccoon"], listings), ("same", "k-raccoon", 1.0))

    def test_between_two_stations_with_the_same_shows_the_first_candidate_wins(self):
        mine = shows("Cat Courtroom", "Judge Whiskers")
        listings = {"k-raccoon": shows("Cat Courtroom", "Judge Whiskers"),
                    "k-raccoon-hd": shows("Cat Courtroom", "Judge Whiskers")}
        self.assertEqual(plexmatch.judge(mine, ["k-raccoon-hd", "k-raccoon"], listings)[:2], ("same", "k-raccoon-hd"))

    def test_another_country_s_channel_of_the_same_name_is_refused(self):
        mine = shows("Home Comforts for Cats", "Teleshopping", "Teleshopping")
        listings = {"k-raccoon": shows("Cat Courtroom", "Judge Whiskers", "Raccoon Tonight")}
        self.assertEqual(plexmatch.judge(mine, ["k-raccoon"], listings), ("different", "", 0.0))

    def test_a_channel_with_no_shows_of_its_own_is_only_a_suggestion(self):
        listings = {"k-court": shows("Cat Courtroom", "Judge Whiskers")}
        self.assertEqual(plexmatch.judge([], ["k-court"], listings), ("unverified", "k-court", None))

    def test_a_suggestion_needs_one_candidate_only(self):
        listings = {"k-raccoon": shows("A", "B"), "k-raccoon-p": shows("C", "D")}
        self.assertEqual(plexmatch.judge([], ["k-raccoon", "k-raccoon-p"], listings), ("unverified", "", None))

    def test_a_station_plex_lists_nothing_for_cannot_verify(self):
        mine = shows("Cat Courtroom", "Judge Whiskers")
        self.assertEqual(plexmatch.judge(mine, ["k-court"], {"k-court": []}), ("unverified", "k-court", None))

    def test_no_candidates(self):
        self.assertEqual(plexmatch.judge(shows("A", "B"), [], {}), ("none", "", None))


if __name__ == "__main__":
    unittest.main()
