import datetime
import tempfile
import unittest
from collections import namedtuple
from unittest import mock

from app import guide
from app.guide import index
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


def program(title, subtitle="", genres=""):
    return index.Program("c", KICKOFF, KICKOFF + 3 * 3600, title, subtitle, "", "", "", genres=genres)


class OtherShowTest(unittest.TestCase):
    """What a guide program says of a game: True, the game; False, two other teams; None, not settled."""

    def says(self, title, subtitle, *teams):
        return match._names_game(program(title, subtitle), teams)

    def test_names_the_game(self):
        for title, subtitle, *teams in (
                ("NFL Football", "Carolina Panthers at Pittsburgh Steelers", "Pittsburgh Steelers", "Carolina Panthers"),
                ("CFP Quarterfinal at the Rose Bowl", "Texas vs. Wake Forest", "Texas Longhorns", "Wake Forest Demon Deacons"),
                ("College Football", "AutoZone Liberty Bowl: Iowa State vs. LSU", "Iowa State Cyclones", "LSU Tigers"),
                ("College Football", "#5 Texas vs. No. 8 Wake Forest", "Texas Longhorns", "Wake Forest Demon Deacons"),
                ("College Football", "5 Ohio St. at 8 Penn St.", "Ohio State Buckeyes", "Penn State Nittany Lions"),
                ("MLB Baseball", "New York Yankees at the Boston Red Sox", "New York Yankees", "Boston Red Sox"),
                ("College Football", "Miami (OH) at Toledo", "Miami (OH) RedHawks", "Toledo Rockets"),
                ("NBA Basketball", "Warriors at Suns", "Golden State Warriors", "Phoenix Suns"),
                ("Championship Soccer", "Preston vs. West Ham", "Preston North End", "West Ham United")):
            self.assertIs(self.says(title, subtitle, *teams), True, subtitle)

    def test_a_school_of_a_like_name_is_no_proof(self):
        for subtitle, *teams in (("Washington at Oregon", "Washington State Cougars", "Oregon State Beavers"),
                                 ("Iowa at Kansas", "Iowa State Cyclones", "Kansas State Wildcats"),
                                 ("Texas at Mississippi", "Texas A&M Aggies", "Mississippi State Bulldogs"),
                                 ("Virginia at Michigan", "West Virginia Mountaineers", "Western Michigan Broncos"),
                                 ("Louisiana at Arkansas", "Louisiana Monroe Warhawks", "Arkansas-Pine Bluff Golden Lions")):
            self.assertIsNot(self.says("College Football", subtitle, *teams), True, subtitle)

    def test_not_settled(self):
        eagles = ("Philadelphia Eagles", "Dallas Cowboys")
        for title, subtitle in (("NFL Football", ""), ("NFL", "PHI @ DAL"), ("CFP Final at Rose Bowl", ""),
                                ("CFP Quarterfinal at the Rose Bowl", ""), ("NFL Football", "Dallas Cowboys at Philly")):
            self.assertIsNone(self.says(title, subtitle, *eagles), title + subtitle)
        self.assertIs(self.says("NFL Football", "Carolina Panthers at Pittsburgh Steelers", *eagles), False)

    def test_a_show_that_is_no_sport_is_not_the_game(self):
        teams = ("Philadelphia Eagles", "Dallas Cowboys")
        self.assertTrue(match.other_show(program("Best Medicine", "Hare Today", "Series, Comedy drama"), teams))
        for genres in ("", "Football", "Sports event", "Deportes, Fútbol"):
            self.assertFalse(match.other_show(program("Fox", "", genres), teams), genres)


class DroppedGuessTest(unittest.TestCase):
    """Dec 27, 2026: one Fox station was the first source of three Fox games at once."""

    TEAMS = ("Arizona Cardinals", "New Orleans Saints")

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        patch = mock.patch.object(guide, "CACHE_DIR", folder.name)
        patch.start()
        self.addCleanup(patch.stop)

    def ids(self, cats, readers=None, **kw):
        extra = {"timed": kw.pop("timed", True)}
        g = dict(game(teams=self.TEAMS, casts=[cast("Fox")]), **extra)
        return [s["stream_id"] for s in find([g], cats, guide=readers, **kw)["g1"]]

    def test_only_a_guess_is_dropped(self):
        cats = {1: {"streams": [stream("10", "FOX"),
                                stream("11", "NFL 03: Arizona Cardinals vs New Orleans Saints @ 10:00 AM ET")]}}
        shows = lambda _game: (set(), {("1", "10"), ("1", "11")})
        self.assertIn("10", self.ids(cats))
        self.assertNotIn("10", self.ids(cats, own_shows=shows))
        self.assertIn("11", self.ids(cats, own_shows=shows))
        self.assertIn("10", self.ids(cats, own_shows=shows, timed=False))

    def test_own_channel_then_confirmed_then_guess_whatever_the_provider(self):
        slot = "NFL 03: Arizona Cardinals vs New Orleans Saints @ 10:00 AM ET"
        cats = {1: {"streams": [stream("guess", "FOX")]}, 2: {"streams": [stream("own", "FOX")]},
                3: {"streams": [stream("slot", slot), stream("last", "US: FOX")]}}
        self.assertEqual(self.ids(cats), ["slot", "guess", "own", "last"])
        self.assertEqual(self.ids(cats, own_shows=lambda _game: ({("2", "own")}, set())),
                         ["own", "slot", "guess", "last"])

    def test_provider_history_cannot_rule_out_a_stream(self):
        cats = {1: {"streams": [stream("10", "FOX", tvg="fox")]}}
        for start, title in ((KICKOFF-60, "Carolina Panthers at Pittsburgh Steelers"), (KICKOFF+14400, "Later")):
            with index.Writer("xmltv-1", now=KICKOFF, origin="same") as writer:
                writer.program("fox", start, start+10800, title)
                writer.commit()
        with index.Reader("xmltv-1") as reader:
            self.assertIn("fox", reader.programs(["fox"], KICKOFF, KICKOFF+3600))
            self.assertEqual(self.ids(cats, {1: reader}), ["10"])

    def test_a_stream_whose_provider_guide_names_another_game_is_dropped(self):
        cats = {1: {"streams": [stream("10", "FOX", tvg="other"), stream("11", "FOX", tvg="vague"),
                                stream("12", "WTSP", tvg="right")]}}
        with index.Writer("xmltv-1", now=KICKOFF) as writer:
            for cid, said in (("other", "Carolina Panthers at Pittsburgh Steelers"), ("vague", ""),
                              ("right", "Arizona Cardinals at New Orleans Saints")):
                writer.program(cid, KICKOFF, KICKOFF + 3 * 3600, "NFL Football", said)
            writer.commit()
        with index.Reader("xmltv-1") as reader:
            self.assertEqual(sorted(self.ids(cats, {1: reader})), ["11", "12"])
            # also a backup of the user's own channel that has the game
            here = lambda _game: ({("1", "10"), ("1", "11")}, set())
            self.assertEqual(self.ids(cats, {1: reader}, own_shows=here), ["11", "12"])


def find(games, catalogs, config=CONFIG, **kw):
    return match.find(config, games, catalogs=catalogs, now=NOW, **kw)


class FindTest(unittest.TestCase):
    def test_two_short_club_names_prove_a_dated_feed_before_the_network_guess(self):
        cats = {1: {"streams": [stream(1, "NBCSN"),
                                stream(2, "Peacock 01: Man City v Spurs @ 13 Dec 10am ET", "Peacock"),
                                stream(3, "Peacock 02: Man City v Spurs @ 13 Dec 1pm ET", "Peacock"),
                                stream(4, "Peacock 03: Man United v Spurs @ 13 Dec 10am ET", "Peacock")]}}
        g = game(teams=("Manchester City", "Tottenham Hotspur"))
        self.assertEqual([s["stream_id"] for s in find([g], cats)["g1"]], [2])
        g["broadcasts"] = [cast("NBCSN"), cast("Peacock", "streaming")]
        hits = find([g], cats)["g1"]
        self.assertEqual([(s["stream_id"], s["evidence"]) for s in hits], [(2, True), (1, False)])

    def test_guide_search_finds_full_and_short_club_names_once(self):
        rows = [("full", "Manchester City v Tottenham Hotspur"), ("short", "Man City v Spurs"),
                ("mixed", "Manchester City v Spurs"), ("other", "Man United v Spurs"),
                ("women", "Man City Women v Spurs Women")]
        cats = {1: {"streams": [stream(cid, "Sports", tvg=cid) for cid, _ in rows]}}
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(guide, "CACHE_DIR", folder):
            with index.Writer("sports", now=KICKOFF) as writer:
                for cid, subtitle in rows:
                    writer.program(cid, KICKOFF, KICKOFF + 7200, "Premier League Soccer", subtitle)
                writer.commit()
            with index.Reader("sports") as reader:
                for teams in (("Manchester City", "Tottenham Hotspur"), ("Spurs", "Man City")):
                    seen = []
                    hits = find([game(teams=teams)], cats, guide={1: reader},
                                on_program=lambda g, p: seen.append(p.channel))["g1"]
                    self.assertEqual([s["stream_id"] for s in hits], ["full", "short", "mixed"])
                    self.assertCountEqual(seen, ["full", "short", "mixed"])

    def test_peacock_short_club_names_match_both_sides_before_iptv(self):
        for home, away, listing, package in (
                ("Manchester City", "Hull City", "Man City v. Hull City", "Peacock"),
                ("Liverpool", "Tottenham Hotspur", "Liverpool v. Spurs", "Peacock Premium"),
                ("Nottingham Forest", "Everton", "Nott'm Forest v. Everton", "Peacock"),
                ("Arsenal", "Manchester United", "Arsenal v. Man United", "Peacock Premium")):
            with self.subTest(listing=listing):
                cats = {1: {"streams": [stream(1, listing, "Peacock"), stream(2, listing + " (4K)", "Peacock"),
                                        stream(3, "Man United v. Hull City", "Peacock"),
                                        stream(4, "Man City Women v. Hull City Women", "Peacock")]},
                        3: {"streams": [stream(5, "NBCSN")]}}
                g = game(teams=(away, home), casts=[cast(package, "streaming"), cast("NBCSN")])
                self.assertEqual([s["stream_id"] for s in find([g], cats)["g1"]], [1, 5])

    def test_matchup_in_guide_subtitle_checks_time_squad_and_replays(self):
        Program = namedtuple("Program", "channel start title subtitle")
        title, sides = "Premier League Soccer", "Manchester City vs Hull City"
        programs = [Program("main", KICKOFF - 600, title, sides),
                    Program("other", KICKOFF, title, "Manchester United vs Hull City"),
                    Program("late", KICKOFF + 3600, title, sides),
                    Program("women", KICKOFF, "Women's Super League", sides),
                    Program("replay", KICKOFF, title, sides + " (Replay)"),
                    Program("ultra", KICKOFF, title, sides + " (4K)")]
        reader = mock.Mock()
        reader.search.return_value = programs
        cats = {1: {"streams": [stream(p.channel, "NBC Sports 1", tvg=p.channel) for p in programs]}}
        hits = find([game(teams=("Hull City", "Manchester City"))], cats, guide={1: reader})["g1"]
        self.assertEqual([(s["stream_id"], s["evidence"]) for s in hits], [("main", True)])

    def test_uhd_variants_are_not_sports_sources(self):
        names = ["ESPN Uᴴᴰ", "Sky Ultra HD 1", "Ultra-HD", "UltraHD", "2160p50", "3840x2160", "ESPN FHD"]
        cats = {3: {"streams": [stream(i, "Arsenal v. Bournemouth (" + name + ")", "Peacock")
                                for i, name in enumerate(names)] + [stream(7, "US: NBCSN", "EN | 4K UHD")]}}
        hits = find([game(casts=[cast("Peacock"), cast("NBCSN")])], cats)["g1"]
        self.assertEqual([s["stream_id"] for s in hits], [6])

    def test_peacock_event_row_for_peacock_broadcast(self):
        cats = {3: {"streams": [stream(7, "Arsenal v. Bournemouth", "US| Peacock Events"),
                                stream(8, "Chelsea v. Everton", "US| Peacock Events")]}}
        got = find([game(casts=[cast("Peacock", "streaming")])], cats)["g1"]
        self.assertEqual([s["stream_id"] for s in got], [7])
        self.assertEqual(got[0]["why"], "package Peacock")
        self.assertFalse(got[0]["evidence"])
        self.assertEqual(set(got[0]), {"provider", "provider_name", "provider_kind", "stream_id", "name", "group", "why",
                                       "evidence"})

    def test_fox_4k_for_fox(self):
        # the only FOX proper is its 4K feed: never picked automatically, so the game has no source here
        cats = {3: {"streams": [stream(1, "US: FOX 4K"), stream(2, "FOX News HD"), stream(3, "Fox Sports 1")]}}
        got = find([game(casts=[cast("Fox")])], cats)["g1"]
        self.assertEqual(got, [])

    def test_hd_before_4k(self):
        # 4K/UHD feeds are not listed at all any more (they rank nowhere: automatic choice skips them);
        # the HD copies carry the game.
        cats = {3: {"streams": [stream(1, "US: FOX 4K"), stream(2, "US: FOX"), stream(3, "ESPN UHD"),
                                stream(4, "ESPN 2160p"), stream(5, "ESPN HD")]}}
        got = find([game(casts=[cast("Fox"), cast("ESPN")])], cats)["g1"]
        self.assertEqual([s["name"] for s in got], ["US: FOX", "ESPN HD"])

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
        self.assertEqual(sorted(s["stream_id"] for s in got), [2, 3])   # the 4K BTN feed is never picked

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
            def search(self, text, channels, start, stop, limit, *, fresh_only):
                assert fresh_only
                self.asked = (text, channels)
                assert "CH.ONE" in channels, "the index compares channel ids case-sensitively"
                return [Program("CH.ONE", KICKOFF, "Premier League: Bournemouth vs Arsenal"),
                        Program("ch.two", KICKOFF, "Premier League: Arsenal Women vs Bournemouth Women"),
                        Program("ch.two", KICKOFF + 3600, "Premier League: Bournemouth vs Arsenal")]

        reader = Reader()
        cats = {3: {"streams": [stream(9, "Channel One", tvg="CH.ONE"), stream(10, "Channel Two", tvg="ch.two")]}}
        got = find([game()], cats, guide={3: reader})["g1"]
        self.assertEqual([(s["stream_id"], s["evidence"]) for s in got], [(9, True)])
        self.assertEqual(reader.asked, ("bournemouth arsenal", ["CH.ONE", "ch.two"]))
        late = game(start=KICKOFF + 2 * 86400)
        self.assertEqual(find([late], cats, guide={3: reader})["g1"], [])

    def test_program_after_kickoff_can_fill_details_without_adding_a_stream(self):
        cats = {3: {"streams": [stream(1, "Live TV", tvg="feed")]}}
        p = namedtuple("Program", "channel start title")("feed", KICKOFF, "Bournemouth vs Arsenal")
        reader = mock.Mock()
        reader.search.return_value = [p]
        fill = mock.Mock()
        live = game()
        got = match.find(CONFIG, [live], catalogs=cats, guide={3: reader}, on_program=fill,
                         now=datetime.datetime.fromtimestamp(KICKOFF + 60, datetime.timezone.utc))
        self.assertEqual(got["g1"], [])
        fill.assert_called_once_with(live, p)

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

    def test_ncaaw_keeps_ncaa_and_names_both_sides_women(self):
        cats = {3: {"streams": [stream(1, "NCAAW: UConn vs. South Carolina", "Peacock")]}}
        women = game(teams=("UConn Women", "South Carolina Women"), casts=[cast("Peacock", "streaming")])
        self.assertEqual([s["stream_id"] for s in find([women], cats)["g1"]], [1])
        men = game(teams=("UConn", "South Carolina"), casts=[cast("Peacock", "streaming")])
        self.assertEqual(find([men], cats)["g1"], [])
        self.assertEqual(match._words("NCAAW"), match._words("NCAA Women"))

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

    def test_guide_channel_ids_are_case_sensitive(self):
        # The guide index compares channel ids case-sensitively ("TV20WMYD.us"): a program from
        # "CH.ONE" must attach only to the stream whose tvg-id is "CH.ONE", never to "ch.one".
        Program = namedtuple("Program", "channel start title")

        class Reader:
            def search(self, text, channels, start, stop, limit, *, fresh_only):
                assert fresh_only
                self.asked = channels
                return [Program("CH.ONE", KICKOFF, "Bournemouth v Arsenal"),
                        Program("ch.one", KICKOFF, "Bournemouth v Arsenal")]

        reader = Reader()
        cats = {3: {"streams": [stream(1, "Upper", tvg="CH.ONE"), stream(2, "Lower", tvg="ch.one")]}}
        now = datetime.datetime(2026, 12, 13, 12, 0, tzinfo=datetime.timezone.utc)
        got = match.find(CONFIG, [game()], catalogs=cats, now=now, guide={3: reader})["g1"]
        self.assertEqual(sorted(s["stream_id"] for s in got), [1, 2])   # each program to its own stream
        self.assertEqual(reader.asked, ["CH.ONE", "ch.one"])              # asked as written, both cases

    def test_tuner_callsign_matches_its_network(self):
        # A tuner names its channels by call sign ("KTVU-HD"), and a game names the network
        # ("FOX"). The map is the Gracenote index's: call sign -> its affiliate network.
        stations = {"calls": {"KTVU": "FOX", "KPIX": "CBS", "KGO": "ABC", "WCBS": "CBS"}}
        cats = {2: {"streams": [stream("2.1", "KTVU-HD", "HDHomeRun"), stream("5.1", "KPIX-TV", "HDHomeRun"),
                                stream("7.1", "KGO-HD", "HDHomeRun")]}}
        got = find([game(casts=[cast("Fox"), cast("CBS"), cast("ABC")])], cats, stations=stations)["g1"]
        self.assertEqual([s["stream_id"] for s in got], ["2.1", "5.1", "7.1"])
        self.assertEqual([s["why"] for s in got],
                         ["broadcaster Fox (KTVU)", "broadcaster CBS (KPIX)", "broadcaster ABC (KGO)"])
        self.assertEqual([s["provider_kind"] for s in got], ["hdhomerun"] * 3)
        self.assertEqual(match.badge(got), "hdhomerun")

    def test_numbered_tuner_name_is_bare_only_for_a_broadcast_network(self):
        cats = {2: {"streams": [stream("703", "ESPN 3", "HDHomeRun"), stream("11.1", "FOX 11", "HDHomeRun")]}}
        got = find([game(casts=[cast("ESPN"), cast("Fox")])], cats)["g1"]
        self.assertEqual([s["stream_id"] for s in got], ["11.1"])

    def test_tuner_callsign_needs_the_index(self):
        # Without the station map a tuner channel is just a call sign: it never matches a network name.
        cats = {2: {"streams": [stream("2.1", "KTVU-HD", "HDHomeRun")]}}
        self.assertEqual(find([game(casts=[cast("Fox")])], cats)["g1"], [])
        self.assertEqual(find([game(casts=[cast("Fox")])], cats, stations={})["g1"], [])

    def test_tuner_subchannel_is_not_the_network(self):
        # 2.2 is a diginet under the same call sign, not the FOX affiliate proper. The name
        # carries the call sign too, so the stream-id guard (.2 and up) is what excludes it.
        stations = {"calls": {"KTVU": "FOX"}}
        cats = {2: {"streams": [stream("2.1", "KTVU-HD", "HDHomeRun"), stream("2.2", "KTVU 2.2", "HDHomeRun"),
                                stream("2.3", "FOXWX", "HDHomeRun")]}}
        got = find([game(casts=[cast("Fox")])], cats, stations=stations)["g1"]
        self.assertEqual([s["stream_id"] for s in got], ["2.1"])

    def test_tuner_callsign_spellings(self):
        # GuideNames vary: "KTVU FOX", "WCBS-TV (CBS)", a Canadian "CBC" station, and a plain
        # "FOX 11" is the network by name, not a call sign at all.
        stations = {"calls": {"KTVU": "FOX", "WCBS": "CBS"}}
        cats = {2: {"streams": [stream("2.1", "KTVU FOX", "HDHomeRun"), stream("2.1c", "WCBS-TV (CBS)", "HDHomeRun"),
                                stream("11.1", "FOX 11", "HDHomeRun")]}}
        got = find([game(casts=[cast("Fox"), cast("CBS")])], cats, stations=stations)["g1"]
        self.assertEqual([(s["stream_id"], s["why"]) for s in got],
                         [("2.1", "broadcaster Fox (KTVU)"), ("2.1c", "broadcaster CBS (WCBS)"),
                          ("11.1", "broadcaster Fox")])

    def test_callsign_tier_is_tuners_only(self):
        # The bridge is for tuners: an IPTV stream named like a call sign never becomes the
        # network's source, and a tuner call sign absent from the map matches nothing.
        stations = {"calls": {"KTVU": "FOX"}}
        iptv = {3: {"streams": [stream(9, "KTVU-HD", "HDHomeRun")]}}
        self.assertEqual(find([game(casts=[cast("Fox")])], iptv, stations=stations)["g1"], [])
        unmapped = {2: {"streams": [stream("22.1", "KRCB-DT", "HDHomeRun")]}}
        self.assertEqual(find([game(casts=[cast("Fox")])], unmapped, stations=stations)["g1"], [])

    def test_a_duplicate_tv_entry_keeps_a_streaming_package_match(self):
        # Two sources report the same network in the same country, one TV and one streaming: the
        # merged entry must still allow package matching (the streaming kind wins the merge).
        cats = {3: {"streams": [stream(7, "Arsenal v. Bournemouth", "US| Peacock Events")]}}
        casts = [{"country": "US", "name": "Peacock", "kind": "tv"},
                 {"country": "US", "name": "Peacock", "kind": "streaming"}]
        got = find([game(casts=casts)], cats)["g1"]
        self.assertEqual([s["stream_id"] for s in got], [7])

    def test_us_broadcasts_keeps_an_unknown_country_when_there_is_no_us(self):
        # The row says who carries the game, as the README promises; matching keeps its own rule.
        self.assertEqual([c["name"] for c in match.us_broadcasts(
            [{"country": "Japan", "name": "Fuji TV", "kind": "tv"}])], ["Fuji TV"])

    def test_same_network_in_two_countries_matches_both(self):
        # No US cast: both countries' same-named networks match their own country's streams.
        cats = {3: {"streams": [stream(1, "GB: Sky Sports Main Event"), stream(2, "IE: Sky Sports Main Event")]}}
        casts = [cast("Sky Sports Main Event", country="United Kingdom"),
                 cast("Sky Sports Main Event", country="Ireland")]
        got = find([game(casts=casts)], cats)["g1"]
        self.assertEqual(sorted(s["stream_id"] for s in got), [1, 2])

    def test_a_us_cast_does_not_hide_other_countries(self):
        # Matching stays general: a US cast alongside a GB cast still matches the GB stream.
        cats = {3: {"streams": [stream(1, "US: Peacock"), stream(2, "GB: Sky Sports Main Event")]}}
        casts = [cast("Peacock", "streaming"), cast("Sky Sports Main Event", country="United Kingdom")]
        got = find([game(casts=casts)], cats)["g1"]
        self.assertEqual(sorted(s["stream_id"] for s in got), [1, 2])

    def test_netflix_and_ppv_packages_match_like_other_streamers(self):
        # A game only on Netflix (a WWE premium live event) or PPV: the schedule source may list it as a
        # plain channel (TheSportsDB's TV listings are kind "tv"), so the package tier must know the names,
        # and the provider's Netflix/PPV group carries the event rows naming both sides.
        cats = {1: {"streams": [stream(7, "WWE: Cody Rhodes vs. Roman Reigns", "Netflix Events"),
                                stream(8, "UFC 320: Ankalaev vs. Pereira", "PPV")]}}
        fight = game(teams=("Cody Rhodes", "Roman Reigns"), casts=[cast("Netflix")])
        got = find([fight], cats)["g1"]
        self.assertEqual([(s["stream_id"], s["why"]) for s in got], [(7, "package Netflix")])
        ppv = game(teams=("Magomed Ankalaev", "Alex Pereira"), casts=[cast("PPV")])
        got = find([ppv], cats)["g1"]
        self.assertEqual([(s["stream_id"], s["why"]) for s in got], [(8, "package PPV")])

    def test_4k_streams_are_never_a_source(self):
        # A 4K feed is never picked for a game, by any tier: with an HD copy beside it only the HD one is
        # listed, and a game carried only in 4K reads as no source (automatic choice only; a 4K stream a
        # user adds to a channel by hand still plays there).
        cats = {3: {"streams": [stream(1, "FOX 4K", "US Sports"), stream(2, "FOX HD", "US Sports"),
                                stream(3, "Arsenal v. Bournemouth 4K", "Peacock")]}}
        got = find([game(casts=[cast("Fox"), cast("Peacock", "streaming")])], cats)["g1"]
        self.assertEqual([s["stream_id"] for s in got], [2])
        only = {3: {"streams": [stream(1, "FOX 4K", "US Sports")]}}
        self.assertEqual(find([game(casts=[cast("Fox")])], only)["g1"], [])

    def test_replays_never_count(self):
        cats = {3: {"streams": [stream(1, "Arsenal v. Bournemouth (Replay)", "Peacock"),
                                stream(2, "EPL 01: Arsenal vs Bournemouth Highlights @ 10:00 AM ET"),
                                stream(3, "FOX Classic")]}}
        got = find([game(casts=[cast("Peacock", "streaming"), cast("Fox")])], cats)["g1"]
        self.assertEqual(got, [])


if __name__ == "__main__":
    unittest.main()


UFC = int(datetime.datetime(2026, 12, 12, 22, 0, tzinfo=datetime.timezone.utc).timestamp())     # 5 PM ET


def event(key, title, start, sport="Combat", stop=None, timed=True, final=False):
    return {"key": key, "start": start, "stop": stop, "title": title, "sport": sport, "country": "", "league": "",
            "teams": [], "broadcasts": [], "timed": timed, "final": final}


class TeamlessTest(unittest.TestCase):
    """Games without two sides (a card, a race, a tournament) found by their event's name. The stream names are
    production's catalog of Dec 12, 2026."""

    CATS = {3: {"streams": [
        stream(1, "Paramount+ 19: UFC: UFC 335: English @ 12 Dec 05:00 PM ET", "USA | Paramount+ Sports Event"),
        stream(2, "DAZN CA 52: UFC 335: Oliveira vs. Lopes @ 12 Dec 09:00 PM ET", "CA | Dazn Events"),
        stream(3, "Sportsnet+ 13: UFC 335 - Oliveira vs. Lopes Prelims @ 12 Dec 07:00 PM ET", "CA | Sportsnet +"),
        stream(4, "LIVE EVENT 27 - UFC 334: Multiview", "Live Pay-Per View"),
        stream(5, "LIVE EVENT 01 - 5pm UFC 335 UFC 335 Oliveira v Lopes", "Live Pay-Per View"),
        stream(6, "US: UFC", "USA | Pluto TV"),
        stream(7, "Paramount+ 30: UFC: UFC 336: English @ 19 Dec 05:00 PM ET", "USA | Paramount+ Sports Event"),
        stream(10, "TSN+ 08: PGA/LPGA TOUR: Grant Thornton Invitational - Round 2 @ 12 Dec 03:00 PM ET", "CA | TSN+"),
        stream(11, "CBC Gem 01: FIS Alpine Skiing World Cup: Men's Giant Slalom Run 1 - Val d'Isère @ 12 Dec 04:00 AM ET",
               "CA | CBC Gem Sports"),
        stream(12, "CBC Gem 06: FIS Freestyle Ski World Cup: Women's Moguls - Ruka @ 12 Dec 05:15 AM ET",
               "CA | CBC Gem Sports"),
        stream(13, "Disney+ Events 56: 2026/27 World Darts Championship (First Round) @ 12 Dec 02:00 PM ET"),
        stream(14, "ESPN+ 60: UFC 335 Countdown @ 12 Dec 04:45 PM ET", "USA | ESPN+"),
        stream(15, "Sportsnet+ 18: UFC 335 - Oliveira vs. Lopes @ 12 Dec 08:50 PM ET", "CA | Sportsnet +")]}}

    def ids(self, g, **kw):
        return [(s["stream_id"], s["evidence"]) for s in find([g], self.CATS, **kw)[g["key"]]]

    def test_a_card_is_found_by_its_name_and_time(self):
        # production's UFC 335 as indexed at 6 PM ET: ESPN's start (5 PM ET), no stop, already "final"
        got = find([event("ufc", "UFC 335: Oliveira vs. Lopes", UFC, final=True)], self.CATS)["ufc"]
        # the prelims and the main card at 8:50 and 9 PM are the card's too; its countdown show, another card, a
        # stream without a time and a channel are not
        self.assertEqual([(s["stream_id"], s["evidence"]) for s in got], [(1, True), (2, True), (3, True), (15, True)])
        self.assertTrue(got[0]["why"].startswith("event UFC 335"))

    def test_a_tournament_is_found_on_any_of_its_days(self):
        thu = UFC - 41 * 3600       # Dec 11 05:00Z to Dec 14 05:00Z, as ESPN lists it
        self.assertEqual(self.ids(event("gt", "Grant Thornton Invitational", thu, "Golf", stop=thu + 3 * 86400)),
                         [(10, True)])

    def test_late_main_broadcast_does_not_widen_the_card_match_window(self):
        fight = dict(event("x", "Devin Haney vs Liam Paro", UFC), main_start=UFC + 4 * 3600)
        cats = {3: {"streams": [stream(1, "DAZN US 01: Haney vs. Paro @ 12 Dec 08:00 PM ET"),
                                stream(2, "DAZN US 02: Haney vs. Paro @ 13 Dec 12:30 AM ET")]}}
        self.assertEqual([s["stream_id"] for s in find([fight], cats)["x"]], [1])

    def test_surname_match_checks_show_prefix_and_accepts_quality_notes(self):
        fight = event("x", "Devin Haney vs Liam Paro", UFC)
        for label, note, matches in (("PPV", " (HD)", True), ("Prelims", "", False),
                                     ("Undercard", " (HD)", False), ("Preliminaries", "", False),
                                     ("Post-Fight Show", "", False), ("Countdown", "", False),
                                     ("Buy In", "", False), ("Pre-Show", "", False), ("Analysis", "", False)):
            with self.subTest(label=label):
                name = "%s 01: Haney vs Paro @ 12 Dec 09:00 PM ET%s" % (label, note)
                self.assertEqual(bool(find([fight], {3: {"streams": [stream(1, name)]}})["x"]), matches)

    def test_named_fight_can_be_listed_by_both_surnames(self):
        cats = {3: {"streams": [stream(i, "DAZN US %02d: %s @ 12 Dec 08:00 PM ET" % (i, title))
                                for i, title in enumerate(("Haney vs. Paro", "Paro v Haney (en Espanol)",
                                                           "Other Haney vs Liam Paro", "Haney vs. Jones",
                                                           "Haney vs. Paro: Prelims", "Haney vs. Paro Replay",
                                                           "Haney vs. Paro Countdown", "Haney and Paro",
                                                           "Haney vs. Paro (Undercard)",
                                                           "Haney vs. Paro (Preliminaries)",
                                                           "Haney vs. Paro (Post-Fight Show)",
                                                           "Haney vs. Paro (Spanish Countdown)"))]}}
        fight = event("x", "Devin Haney vs Liam Paro", UFC)
        self.assertEqual([s["stream_id"] for s in find([fight], cats)["x"]], [0, 1])
        for other in (dict(fight, sport="Tennis"), dict(fight, timed=False), dict(fight, start=UFC - 86400),
                      dict(fight, title="UFC 335: Devin Haney vs Liam Paro")):
            self.assertEqual(find([other], cats)["x"], [])

    def test_full_card_takes_the_later_fight_broadcast_or_an_explicit_main_card(self):
        fight = event("x", "Devin Haney vs Liam Paro", UFC)

        def times(*rows, game=fight):
            out = []
            cats = {3: {"streams": [stream(i, row) for i, row in enumerate(rows)]}}
            find([game], cats, on_main=lambda g, when, explicit: out.append((when, explicit)))
            return out

        whole = "PPV 01: Devin Haney vs Liam Paro @ 12 Dec 05:00 PM ET"
        for gap in (1, 2, 3, 4):
            later = "DAZN US 31: Haney vs. Paro @ 12 Dec %02d:00 PM ET" % (5 + gap)
            self.assertEqual(times(whole, later), [(UFC + gap * 3600, False)])
        self.assertEqual(times(whole), [])    # it could be the first prelims
        self.assertEqual(times(later, "PPV 02: Devin Haney vs Liam Paro @ 12 Dec 06:00 PM ET"), [])
        main = "PPV 02: Haney vs Paro (Main Card) @ 12 Dec 07:00 PM ET"
        self.assertEqual(times(later, main), [(UFC + 7200, True)])
        for g in (dict(fight, final=True), dict(fight, stop=UFC + 3600), dict(fight, timed=False),
                  dict(fight, sport="Tennis"), dict(fight, teams=[{"name": "Haney"}, {"name": "Paro"}])):
            self.assertEqual(times(main, game=g), [])

    def test_main_card_time_does_not_need_a_sides_separator(self):
        g = event("ufc", "UFC 335: Oliveira vs. Lopes", UFC)
        for date in ("(12 Dec 09:00 PM ET)", "@ 12 Dec 09:00 PM ET"):
            rows = [stream(1, "PPV 01: UFC 335: Main Card " + date), stream(2, "Sports HD")]
            main = mock.Mock()
            with mock.patch.object(match.events, "parse", wraps=match.events.parse) as parse:
                got = find([g], {3: {"streams": rows}}, on_main=main)["ufc"]
            self.assertEqual([s["stream_id"] for s in got], [1], date)
            main.assert_called_once_with(g, UFC + 4 * 3600, True)
            self.assertEqual(parse.call_count, 1)

    def test_no_main_time_from_shows_stale_or_unproven_feeds(self):
        fight = dict(event("x", "Devin Haney vs Liam Paro", UFC), broadcasts=[cast("Fox")])
        rows = ["Fox", "DAZN 10: Haney vs Paro @ 11 Dec 08:00 PM ET", "Haney vs Paro",
                "DAZN 10: Haney vs Paro @ 12 Dec 04:45 PM ET", "DAZN 10: Haney vs Paro @ 13 Dec 01:00 AM ET",
                "DAZN 10: Devin Haney vs Liam Paro 2 @ 12 Dec 08:00 PM ET"]
        rows += ["PPV 01: Devin Haney vs Liam Paro (%s) @ 12 Dec 08:00 PM ET" % tag for tag in
                 ("Prelims", "Undercard", "Replay", "Countdown", "Pre-Fight Show", "UHD", "Multiview", "Buy-In")]
        times = mock.Mock()
        find([fight], {3: {"streams": [stream(i, name) for i, name in enumerate(rows)]}}, on_main=times)
        times.assert_not_called()

    def test_proven_main_card_guide_airing_can_time_a_live_game_without_adding_a_stream(self):
        Program = namedtuple("Program", "channel start title subtitle")
        reader = mock.Mock()
        reader.search.return_value = [Program("ch", UFC + 3600, "UFC 335", "Prelims"),
                                      Program("ch", UFC + 7200, "UFC 335", "Main Card"),
                                      Program("ch", UFC + 10800, "UFC 335", "Main Card Replay"),
                                      Program("other", UFC + 14400, "UFC 335", "Main Card")]
        game = event("x", "UFC 335: Oliveira vs. Lopes", UFC)
        times = mock.Mock()
        got = match.find(CONFIG, [game], catalogs={3: {"streams": [stream(1, "Sports", tvg="ch")]}},
                         now=datetime.datetime.fromtimestamp(UFC + 5 * 3600, datetime.timezone.utc),
                         guide={3: reader}, on_program=mock.Mock(), on_main=times)
        times.assert_called_once_with(game, UFC + 7200, True)
        self.assertEqual(got["x"], [])

    def test_a_bare_ppv_time_needs_the_tag_and_the_day_this_name_first_appeared(self):
        name = "LIVE EVENT 07 - 8pm AEW Worlds End"
        cats = {3: {"streams": [stream(i, name, "PPV") for i in range(4)]}}
        provider = dict(CONFIG["providers"][2], groups=["PPV"],
                        event_groups={"PPV": {"kind": "slots", "zone": "America/New_York"}})
        names = {"3/0": {"name": name, "day": "2026-12-12"},
                 "3/1": {"name": name, "day": "2026-12-11"},
                 "3/2": {"name": "An old name", "day": "2026-12-12"}}
        countdown = name + " (Countdown)"
        cats[3]["streams"].insert(0, stream(4, countdown, "PPV"))
        names["3/4"] = {"name": countdown, "day": "2026-12-12"}
        card = event("x", "Worlds End", UFC + 3 * 3600)
        with mock.patch.object(match.events, "_read_names", return_value=names):
            self.assertEqual(find([card], cats)["x"], [])
            found = find([card], cats, config={"providers": [provider]})["x"]
            times = mock.Mock()
            early = dict(card, start=UFC, league="AEW")
            find([early], cats, config={"providers": [provider]}, on_main=times)
            times.assert_called_once_with(early, UFC + 3 * 3600, False)
            names.pop("3/0")
            find([early], cats, config={"providers": [provider]}, on_main=times)
            self.assertEqual(times.call_count, 1)
        self.assertEqual([s["stream_id"] for s in found], [0])
        self.assertNotIn("3/3", names)

    def test_guide_broadcast_uses_both_surnames_and_rechecks_the_stop_after_kickoff(self):
        fight = event("fight", "Devin Haney vs Liam Paro", KICKOFF)
        cats = {3: {"streams": [stream(1, "Boxing", tvg="box")]}}
        main = KICKOFF + 5 * 3600
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(guide, "CACHE_DIR", folder):
            for elapsed, stop in ((-60, main + 12600), (8 * 3600, main + 15300)):
                now = datetime.datetime.fromtimestamp(KICKOFF + elapsed, datetime.timezone.utc)
                with index.Writer("xmltv-3", now=now.timestamp()) as writer:
                    writer.program("box", main, stop, "Boxing", "Haney vs. Paro (Main Card)")
                    writer.commit()
                times, fill, starts = mock.Mock(), mock.Mock(), mock.Mock()
                with index.Reader("xmltv-3") as reader:
                    got = match.find(CONFIG, [fight], catalogs=cats, guide={3: reader}, now=now,
                                     on_broadcast=times, on_program=fill, on_main=starts)
                times.assert_called_once_with(fight, main, stop)
                starts.assert_called_once_with(fight, main, True)
                self.assertEqual(fight["start"], KICKOFF)
                self.assertEqual(got["fight"], [])
                fill.assert_not_called()

    def test_surname_listing_can_time_the_main_card_without_a_guide_stop(self):
        fight = event("fight", "Devin Haney vs Liam Paro", KICKOFF)
        cats = {3: {"streams": [stream(1, "Boxing", tvg="box")]}}
        main = KICKOFF + 4 * 3600
        Program = namedtuple("Program", "channel start stop title subtitle")
        live = Program("box", main, main + 1800, "Haney vs. Paro", "Main Card")
        for programs, expected in (
                ([live], (main, True)),
                ([live._replace(stop=None, subtitle="")], (main, False)),
                ([live, live._replace(start=main - 7200, subtitle="")], (main, True)),
                ([live, live._replace(start=main - 7200)], None),
                ([live._replace(start=KICKOFF, subtitle="")], None),
                ([live._replace(subtitle="Main Card Promo")], None),
                ([live._replace(subtitle="Prelims")], None)):
            with self.subTest(programs=programs):
                reader = mock.Mock(source="xmltv-3")
                reader.search.return_value = programs
                reader.has_explicit_stop.return_value = False
                starts, times, fill = mock.Mock(), mock.Mock(), mock.Mock()
                got = find([fight], cats, guide={3: reader}, on_main=starts, on_broadcast=times, on_program=fill)
                if expected:
                    starts.assert_called_once_with(fight, *expected)
                else:
                    starts.assert_not_called()
                times.assert_not_called()
                fill.assert_not_called()
                self.assertEqual(got["fight"], [])
                self.assertEqual(reader.search.call_count, 2)

    def test_main_time_checks_surname_listing_against_dated_feed(self):
        fight = event("fight", "Devin Haney vs Liam Paro", KICKOFF)
        reader = mock.Mock(source="xmltv-3")
        main = KICKOFF + 4 * 3600
        reader.search.return_value = [index.Program("box", main, main + 3600, "Haney vs. Paro", "Main Card", "", "", "")]
        reader.has_explicit_stop.return_value = False
        for label in ("", " (Main Card)"):
            row = stream(2, "PPV 02: Haney vs Paro%s @ 13 Dec 12:00 PM ET" % label)
            cats = {3: {"streams": [stream(1, "Boxing", tvg="box"), row]}}
            starts = mock.Mock()
            hits = find([fight], cats, guide={3: reader}, on_main=starts, on_broadcast=mock.Mock())["fight"]
            self.assertEqual([s["stream_id"] for s in hits], [2])
            if label:
                starts.assert_not_called()  # the two labeled times disagree
            else:
                starts.assert_called_once_with(fight, main, True)

    def test_broadcast_prefers_one_main_program_over_the_first_part_of_the_card(self):
        fight = event("fight", "UFC 335: Oliveira vs. Lopes", KICKOFF)
        cats = {3: {"streams": [stream(1, "Sports", tvg="ch"), stream(2, "Sports HD", tvg="ch")]}}
        Program = namedtuple("Program", "channel start stop title subtitle")
        main = KICKOFF + 7200
        full = Program("ch", KICKOFF, main, "UFC 335", "")
        live = Program("ch", main, main + 10800, "UFC 335", "Main Card")
        short = live._replace(stop=main + 1800)
        partial = live._replace(stop=None)
        reader = mock.Mock()
        for g, programs, expected in (
                (fight, [full], full),
                (fight, [full, live, live], live),
                (fight, [short, partial], short),
                (fight, [short, partial._replace(start=main + 900)], short),
                (fight, [short, partial._replace(start=short.stop)], None),
                (fight, [short, partial._replace(start=main + 3600)], None),
                (fight, [partial._replace(start=main + 3600), live], None),
                (fight, [live, full._replace(start=live.stop, stop=live.stop + 3600)], live),
                (fight, [full, live._replace(subtitle="Oliveira vs Lopes")], live),
                (dict(fight, title="UFC 335: Main Card", start=main), [live], live),
                (dict(fight, title="UFC 335 Main Card", start=main), [live._replace(subtitle="")], live),
                (dict(fight, main_start=main), [full], None),
                (fight, [full, live._replace(stop=None)], None),
                (fight, [live._replace(stop=main)], None),
                (fight, [live._replace(title="UFC 335: Inside the Camp")], None),
                (fight, [live._replace(subtitle="Gomez vs Lopes")], None),
                (fight, [live, live._replace(stop=live.stop + 60)], None),
                (fight, [live, live._replace(start=main + 3600)], None)):
            with self.subTest(game=g, programs=programs):
                reader.search.return_value = programs
                times = mock.Mock()
                find([g], cats, guide={3: reader}, on_broadcast=times)
                if expected:
                    times.assert_called_once_with(g, expected.start, expected.stop)
                else:
                    times.assert_not_called()
        reader.search.return_value = [live]
        reader.has_explicit_stop.return_value = False
        times = mock.Mock()
        find([fight], cats, guide={3: reader}, on_broadcast=times)
        times.assert_not_called()

    def test_broadcast_rejects_unrelated_rows_and_sideshows_in_either_field(self):
        fight = event("fight", "Devin Haney vs Liam Paro", KICKOFF)
        cats = {3: {"streams": [stream(1, "Boxing", tvg="ch"), stream(2, "UHD", tvg="ultra")]}}
        Program = namedtuple("Program", "channel start stop title subtitle")
        live = Program("ch", KICKOFF, KICKOFF + 10800, fight["title"], "")
        reader = mock.Mock()
        bad = [live._replace(channel="CH"), live._replace(channel="ultra"), live._replace(stop=None),
               live._replace(start=KICKOFF - 86400), live._replace(start=KICKOFF + 86400, stop=KICKOFF + 90000)]
        bad += [live._replace(title=s) for s in ("Haney and Paro", "Other Haney vs Liam Paro", "Haney vs. Jones",
                                                "Devin Haney vs Liam Paro 2", "Haney vs. Paro: Countdown")]
        for label in ("Replay", "Promo", "Weigh-in", "Prelims", "Under Card", "Pre-Fight", "Post Show",
                      "Preview", "Multiview", "Highlights", "Main Card (4K)"):
            bad.extend([live._replace(title=live.title + " " + label), live._replace(subtitle=label)])
        for p in bad:
            with self.subTest(program=p):
                reader.search.return_value = [p]
                times = mock.Mock()
                find([fight], cats, guide={3: reader}, on_broadcast=times)
                times.assert_not_called()
        reader.search.return_value = [live._replace(title="UFC 336", subtitle="UFC 335: Main Card")]
        times = mock.Mock()
        find([dict(fight, title="UFC 335")], cats, guide={3: reader}, on_broadcast=times)
        times.assert_not_called()

    def test_broadcast_uses_only_provider_guide_and_open_timed_teamless_cards(self):
        fight = event("fight", "UFC 335", KICKOFF)
        cats = {3: {"streams": [stream(1, "Sports", tvg="ch")]}}
        reader = mock.Mock(source="events")
        times = mock.Mock()
        find([fight], cats, guide={3: reader}, on_broadcast=times)
        reader.search.assert_not_called()
        reader.source = "xmltv-3"
        reader.search.return_value = [index.Program("ch", KICKOFF, KICKOFF + 9000, "UFC 335", "", "", "", "")]
        for g in (dict(fight, final=True), dict(fight, timed=False), dict(fight, sport="Golf"),
                  dict(fight, teams=[{"name": "One"}, {"name": "Two"}]), dict(fight, stop=KICKOFF + 3600),
                  dict(fight, title="UFC 335: Early Prelims"), dict(fight, title="UFC 335: Main Card Preview")):
            find([g], cats, guide={3: reader}, on_broadcast=times)
        times.assert_not_called()

    def test_a_race_is_found_by_its_title(self):
        start = UFC - 13 * 3600     # 09:00Z, TheSportsDB's time
        self.assertEqual(self.ids(event("gs", "Mens Giant Slalom at Val d'Isère", start, "Winter Sports")), [(11, True)])

    def test_what_never_matches(self):
        self.assertEqual(self.ids(event("x", "UFC 335", UFC + 4 * 86400)), [])                      # another day
        self.assertEqual(self.ids(event("x", "UFC 335: Oliveira vs. Lopes", UFC, timed=False)), [])  # no clock
        self.assertEqual(self.ids(event("x", "Final", UFC)), [])                                    # one word
        self.assertEqual(self.ids(event("x", "UFC 337", UFC)), [])                                  # another number
        # a game with two sides is still matched by its sides only
        two = dict(event("x", "UFC 335", UFC), teams=[{"name": "Oliveira"}, {"name": "Lopes"}])
        self.assertEqual(self.ids(two), [])

    def test_guide_programs_naming_the_event(self):
        Program = namedtuple("Program", "channel start title")

        class Reader:
            def search(self, text, channels, start, stop, limit, *, fresh_only):
                assert fresh_only
                self.asked = text
                return [Program("ch.one", UFC, "UFC 335: Oliveira vs. Lopes"), Program("ch.two", UFC - 900, "UFC 335 Countdown")]

        reader = Reader()
        cats = {3: {"streams": [stream(9, "Channel One", tvg="ch.one"), stream(8, "Channel Two", tvg="ch.two")]}}
        g = event("ufc", "UFC 335: Oliveira vs. Lopes", UFC)
        now = datetime.datetime.fromtimestamp(UFC - 3600, datetime.timezone.utc)
        got = match.find(CONFIG, [g], catalogs=cats, now=now, guide={3: reader})["ufc"]
        self.assertEqual([(s["stream_id"], s["evidence"]) for s in got], [(9, True)])
        self.assertEqual(reader.asked, "335 ufc")     # every word, in any order

    def test_card_guide_checks_title_and_subtitle_before_matching_or_filling_details(self):
        Program = namedtuple("Program", "channel start title subtitle")
        live = Program("main", KICKOFF, "UFC 335", "Oliveira vs. Lopes")
        programs = [live, Program("replay", KICKOFF, "UFC 335", "Replay"),
                    Program("show", KICKOFF, "UFC 335", "Countdown"),
                    Program("4k", KICKOFF, "UFC 335 (4K)", ""),
                    Program("ultra", KICKOFF, "UFC 335", "Oliveira vs. Lopes (Uᴴᴰ)")]
        reader = mock.Mock()
        reader.search.return_value = programs
        cats = {3: {"streams": [stream(p.channel, "Sports", tvg=p.channel) for p in programs]}}
        g = event("ufc", "UFC 335: Oliveira vs. Lopes", KICKOFF)
        hits = find([g], cats, guide={3: reader})["ufc"]
        self.assertEqual([(s["stream_id"], s["evidence"]) for s in hits], [("main", True)])
        fill = mock.Mock()
        now = datetime.datetime.fromtimestamp(KICKOFF + 60, datetime.timezone.utc)
        match.find(CONFIG, [g], catalogs=cats, now=now, guide={3: reader}, on_program=fill)
        fill.assert_called_once_with(g, live)
