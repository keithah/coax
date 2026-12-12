import datetime
import unittest
from collections import namedtuple

from app.sports import match

NOW = datetime.datetime(2026, 12, 13, 12, 0, tzinfo=datetime.timezone.utc)
KICKOFF = int(datetime.datetime(2026, 12, 13, 15, 0, tzinfo=datetime.timezone.utc).timestamp())


def game(key="g1", teams=("Bournemouth", "Arsenal"), casts=(), start=KICKOFF):
    return {"key": key, "start": start, "stop": start + 7200, "title": " at ".join(teams), "sport": "", "country": "",
            "league": "", "teams": [{"name": t} for t in teams], "broadcasts": list(casts)}


def cast(name, kind="tv", country="US"):
    return {"country": country, "name": name, "kind": kind}


def stream(sid, name, group="Sports", tvg=""):
    return {"stream_id": sid, "name": name, "group": group, "tvg_id": tvg}


CONFIG = {"timezone": "America/New_York", "providers": [
    {"id": 1, "name": "FC", "type": "fastchannels"},
    {"id": 2, "name": "Tuner", "type": "hdhomerun"},
    {"id": 3, "name": "IPTV", "type": "xtream"}]}


def find(games, catalogs, config=CONFIG, **kw):
    return match.find(config, games, catalogs=catalogs, now=NOW, **kw)


class FindTest(unittest.TestCase):
    def test_peacock_event_row_for_peacock_broadcast(self):
        cats = {3: {"streams": [stream(7, "Arsenal v. Bournemouth", "US| Peacock Events"),
                                stream(8, "Chelsea v. Everton", "US| Peacock Events")]}}
        got = find([game(casts=[cast("Peacock", "streaming")])], cats)["g1"]
        self.assertEqual([s["stream_id"] for s in got], [7])
        self.assertEqual(got[0]["why"], "package Peacock")
        self.assertFalse(got[0]["evidence"])
        self.assertEqual(set(got[0]), {"provider", "provider_name", "provider_kind", "stream_id", "name", "why",
                                       "evidence"})

    def test_fox_4k_for_fox(self):
        cats = {3: {"streams": [stream(1, "US: FOX 4K"), stream(2, "FOX News HD"), stream(3, "Fox Sports 1")]}}
        got = find([game(casts=[cast("Fox")])], cats)["g1"]
        self.assertEqual([s["name"] for s in got], ["US: FOX 4K"])

    def test_hd_before_4k(self):
        cats = {3: {"streams": [stream(1, "US: FOX 4K"), stream(2, "US: FOX"), stream(3, "ESPN UHD"),
                                stream(4, "ESPN 2160p"), stream(5, "ESPN HD")]}}
        got = find([game(casts=[cast("Fox"), cast("ESPN")])], cats)["g1"]
        self.assertEqual([s["name"] for s in got], ["US: FOX", "ESPN HD", "US: FOX 4K", "ESPN UHD", "ESPN 2160p"])

    def test_aliases(self):
        cats = {3: {"streams": [stream(1, "USA Network HD"), stream(2, "Golf Channel"),
                                stream(3, "NBC Sports Philadelphia")]}}
        got = find([game(casts=[cast("USA Net"), cast("Golf Chnl"), cast("NBC Sports Phil")])], cats)["g1"]
        self.assertEqual(sorted(s["stream_id"] for s in got), [1, 2, 3])

    def test_espn_short_names(self):
        # ESPN's short broadcaster names, seen live on Dec 11, 2026
        cats = {3: {"streams": [stream(1, "Big Ten Network 4K"), stream(2, "NBC Sports Bay Area"),
                                stream(3, "NBC Sports Boston")]}}
        got = find([game(casts=[cast("BTN"), cast("NBC Sports BA"), cast("NBC Sports BO")])], cats)["g1"]
        self.assertEqual(sorted(s["stream_id"] for s in got), [1, 2, 3])

    def test_package_tier_is_the_package(self):
        # JustWatch names the tier ("Paramount Plus Essential"); the provider group is just "Paramount+"
        cats = {1: {"streams": [stream(4, "English Football League - Cardiff City vs. Southampton", "Paramount+")]}}
        got = find([game(teams=("Southampton", "Cardiff City"), casts=[cast("Paramount Plus Essential", "streaming")])],
                   cats)["g1"]
        self.assertEqual([s["stream_id"] for s in got], [4])

    def test_country_prefix_must_agree(self):
        cats = {3: {"streams": [stream(1, "AU: Fox Footy"), stream(2, "AU: FOX"), stream(3, "FOX", "UK Sports")]}}
        self.assertEqual(find([game(casts=[cast("Fox")])], cats)["g1"], [])
        got = find([game(casts=[cast("Fox", country="Australia")])], cats)["g1"]
        self.assertEqual([s["stream_id"] for s in got], [2])

    def test_broadcast_country_without_a_code_is_not_us(self):
        cats = {3: {"streams": [stream(1, "J Sports 2")]}}
        self.assertEqual(find([game(casts=[cast("J Sports 2", country="Japan")])], cats)["g1"], [])
        self.assertEqual(len(find([game(casts=[cast("J Sports 2", country="")])], cats)["g1"]), 1)

    def test_rank_by_provider_order(self):
        cats = {1: {"streams": [stream("a", "FOX")]}, 2: {"streams": [stream("b", "FOX HD")]},
                3: {"streams": [stream("c", "US: FOX")]}}
        got = find([game(casts=[cast("Fox")])], cats)["g1"]
        self.assertEqual([s["provider_kind"] for s in got], ["fastchannels", "hdhomerun", "iptv"])
        self.assertEqual(match.badge(got), "fastchannels")

    def test_network_before_package_guess_in_one_provider(self):
        cats = {3: {"streams": [stream(1, "Arsenal v. Bournemouth", "Peacock"), stream(2, "FOX")]}}
        got = find([game(casts=[cast("Peacock", "streaming"), cast("Fox")])], cats)["g1"]
        self.assertEqual([s["stream_id"] for s in got], [2, 1])

    def test_event_row_time_must_agree(self):
        cats = {3: {"streams": [stream(1, "EPL 01: Arsenal vs Bournemouth @ 1:00 PM ET")]}}
        self.assertEqual(find([game()], cats)["g1"], [])

    def test_nothing_is_badge_none(self):
        got = find([game(casts=[cast("Fox")])], {3: {"streams": [stream(1, "CNN")]}})["g1"]
        self.assertEqual(got, [])
        self.assertIsNone(match.badge(got))

    def test_disabled_stream_and_provider_off_never_count(self):
        config = {"providers": [{"id": 1, "name": "FC", "type": "fastchannels", "enabled": False},
                                {"id": 3, "name": "IPTV", "type": "m3u"}],
                  "channels": [{"streams": [{"provider": 3, "stream_id": 5, "disabled": True}]}]}
        cats = {1: {"streams": [stream("a", "FOX")]}, 3: {"streams": [stream(5, "FOX"), stream(6, "FOX HD")]}}
        got = find([game(casts=[cast("Fox")])], cats, config=config)["g1"]
        self.assertEqual([(s["provider"], s["stream_id"]) for s in got], [(3, 6)])

    def test_guide_programs(self):
        Program = namedtuple("Program", "channel start title")

        class Reader:
            def search(self, text, channels, start, stop, limit):
                self.asked = (text, channels)
                return [Program("ch.one", KICKOFF, "Premier League: Bournemouth vs Arsenal"),
                        Program("ch.two", KICKOFF, "Premier League: Arsenal Women vs Bournemouth Women"),
                        Program("ch.two", KICKOFF + 3600, "Premier League: Bournemouth vs Arsenal")]

        reader = Reader()
        cats = {3: {"streams": [stream(9, "Channel One", tvg="CH.ONE"), stream(10, "Channel Two", tvg="ch.two")]}}
        got = find([game()], cats, guide={3: reader})["g1"]
        self.assertEqual([(s["stream_id"], s["evidence"]) for s in got], [(9, True)])
        self.assertEqual(reader.asked, ("bournemouth arsenal", ["ch.one", "ch.two"]))
        late = game(start=KICKOFF + 2 * 86400)
        self.assertEqual(find([late], cats, guide={3: reader})["g1"], [])

    def test_evidence_before_guess_in_one_provider(self):
        cats = {3: {"streams": [stream(1, "FOX"), stream(2, "EPL 01: Arsenal vs Bournemouth @ 10:00 AM ET")]}}
        got = find([game(casts=[cast("Fox")])], cats)["g1"]
        self.assertEqual([(s["stream_id"], s["evidence"]) for s in got], [(2, True), (1, False)])
        self.assertTrue(got[0]["why"].startswith("event "))
        self.assertEqual(got[1]["why"], "broadcaster Fox")

    def test_event_row_naming_the_away_side_by_its_initials(self):
        cats = {3: {"streams": [stream(1, "L1 03: PSG vs Marseille @ 10:00 AM ET")]}}
        got = find([game(teams=("Paris Saint-Germain", "Marseille"))], cats)["g1"]
        self.assertEqual([(s["stream_id"], s["evidence"]) for s in got], [(1, True)])

    def test_row_naming_another_match_is_dropped(self):
        cats = {3: {"streams": [stream(1, "FOX: Chelsea vs Everton"), stream(2, "Chelsea v. Everton", "Peacock")]}}
        casts = [cast("FOX: Chelsea vs Everton"), cast("Peacock", "streaming")]
        self.assertEqual(find([game(casts=casts)], cats)["g1"], [])

    def test_womens_league_row_names_both_sides(self):
        # Paramount+ writes the league once: "Barclays Women's Super League - Chelsea vs. London City Lionesses"
        cats = {1: {"streams": [stream(5, "Barclays Women's Super League - Chelsea vs. London City Lionesses",
                                       "Paramount+")]}}
        women = game(teams=("London City Lionesses Women", "Chelsea Women"), casts=[cast("Paramount+", "streaming")])
        self.assertEqual([s["stream_id"] for s in find([women], cats)["g1"]], [5])
        men = game(teams=("London City Lionesses", "Chelsea"), casts=[cast("Paramount+", "streaming")])
        self.assertEqual(find([men], cats)["g1"], [])

    def test_squad_words_are_another_team(self):
        for name in ("Arsenal Women v. Bournemouth Women", "Arsenal (W) v. Bournemouth (W)",
                     "Arsenal U21 v. Bournemouth U21", "Arsenal B v. Bournemouth II", "Arsenal Reserves v. Bournemouth"):
            cats = {3: {"streams": [stream(1, name, "Peacock")]}}
            self.assertEqual(find([game(casts=[cast("Peacock", "streaming")])], cats)["g1"], [], name)
        cats = {3: {"streams": [stream(1, "Arsenal (W) v. Bournemouth (W)", "Peacock")]}}
        women = game(teams=("Bournemouth Women", "Arsenal Women"), casts=[cast("Peacock", "streaming")])
        self.assertEqual(len(find([women], cats)["g1"]), 1)

    def test_club_suffixes_and_vague_names(self):
        cats = {3: {"streams": [stream(1, "Arsenal FC v. AFC Bournemouth", "Peacock"),
                                stream(2, "United v. City", "Peacock")]}}
        got = find([game(casts=[cast("Peacock", "streaming")])], cats)["g1"]
        self.assertEqual([s["stream_id"] for s in got], [1])
        derby = game(teams=("Manchester United", "Manchester City"), casts=[cast("Peacock", "streaming")])
        self.assertEqual(find([derby], cats)["g1"], [])

    def test_replays_never_count(self):
        cats = {3: {"streams": [stream(1, "Arsenal v. Bournemouth (Replay)", "Peacock"),
                                stream(2, "EPL 01: Arsenal vs Bournemouth Highlights @ 10:00 AM ET"),
                                stream(3, "FOX Classic")]}}
        got = find([game(casts=[cast("Peacock", "streaming"), cast("Fox")])], cats)["g1"]
        self.assertEqual(got, [])


if __name__ == "__main__":
    unittest.main()
