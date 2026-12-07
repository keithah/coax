import types
import unittest

from app.guide import match


class FillerTest(unittest.TestCase):
    def test_filler(self):
        for title, names in [
            ("US: FOX Sports 1 FHD @ 11PM", ["US: FOX Sports 1 FHD"]),
            ("Fox Sports 1 11:00 PM", ["FOX SPORTS 1 HD"]),
            ("FOX Sports 1 - 23:00", ["FOX SPORTS 1 HD"]),
            ("No event scheduled", []),
            ("No game today", []),
            ("Up next: Late Show", []),
        ]:
            self.assertTrue(match.is_filler(title, names), title)

    def test_dash_needs_a_clock(self):
        self.assertFalse(match.is_filler("Survivor - 12", ["Survivor"]))
        self.assertTrue(match.is_filler("Fox Sports 1 - 11:00 PM", ["Fox Sports 1"]))
        self.assertTrue(match.is_filler("Fox Sports 1 @ 11", ["Fox Sports 1"]))

    def test_real_programs(self):
        for title, names in [
            ("CNN Newsroom", ["CNN"]),
            ("FOX Sports 2 @ 11PM", ["FOX Sports 1"]),
            ("Dateline", []),
            ("", ["CNN"]),
        ]:
            self.assertFalse(match.is_filler(title, names), title)


US = {"USA"}


class CountryTest(unittest.TestCase):
    def test_marks(self):
        for name, group, want in [
            ("UK| Sky Sports", "", "GBR"),
            ("[CA] TSN 1", "", "CAN"),
            ("NFL| Ravens", "", None),
            ("CNN", "GERMANY NEWS", "DEU"),
            ("US: CNN", "UK News", "USA"),
            ("US - CNN", "", "USA"),
            ("DEU| RTL", "", "DEU"),
            ("U.K| Sky Sports", "", "GBR"),
            ("|UK| Sky Sports", "", "GBR"),
            ("uk: Sky Sports", "", "GBR"),
            ("VIP| ESPN", "", None),
            ("4K| ESPN", "", None),
            ("NFL| Ravens", "UK| Sports", "GBR"),
        ]:
            self.assertEqual(match.country(name, group), want, (name, group))

    def test_words_and_networks_are_not_marks(self):
        for name in ("TV| ESPN", "[TV] ESPN", "CW - WPIX", "BTN: Ohio State", "USA Network", "IN Demand", "PAC-12"):
            self.assertIsNone(match.country(name, ""), name)
        for group in ("TV SHOWS", "CW AFFILIATES", "INDIANA LOCALS", "SPORTS UK", "NEWS GERMANY", "ROMANCE", "", None):
            self.assertIsNone(match.country("CNN", group), group)

    def test_group_names(self):
        for group, want in [
            ("UNITED KINGDOM", "GBR"), ("UK SPORTS", "GBR"), ("SOUTH KOREA | NEWS", "KOR"), ("[FR] Cinéma", "FRA"),
            ("U.S. Sports", "USA"), ("NIGERIA", "NGA"), ("NIGER", "NER"), ("Dominican Republic", "DOM"),
            ("Dominica", "DMA"), ("Côte d'Ivoire", "CIV"), ("Ivory Coast", "CIV"), ("The Netherlands", "NLD"),
            ("Trinidad & Tobago", "TTO"), ("St. Lucia", "LCA"), ("US Virgin Islands", "VIR"), ("Türkiye", "TUR"),
        ]:
            self.assertEqual(match.country("CNN", group), want, group)

    def test_table_is_complete(self):
        rows = [line.split(None, 2) for line in match.COUNTRIES.strip().splitlines()]
        self.assertEqual(len(rows), 249)
        self.assertEqual(len({r[0] for r in rows}), 249)
        self.assertEqual(len({r[1] for r in rows}), 249)
        for _, alpha3, names in rows:
            for name in names.split("/"):
                self.assertEqual(match.country("", name), alpha3, name)

    def test_regions(self):
        self.assertEqual(match.regions({}), {"USA"})
        self.assertEqual(match.regions({"gracenote": {"regions": []}}), {"USA"})
        self.assertEqual(match.regions({"gracenote": {"regions": [
            {"country": "can", "postal": "M5V"}, {"country": "GBR", "postal": "W1A"}]}}), {"CAN", "GBR"})


def channel(station, name, call_sign=""):
    return {"id": station, "device": "d", "source": "s", "number": "1", "name": name, "call_sign": call_sign,
            "station": station, "logo": "", "hd": True, "favorite": False, "enabled": True, "collections": []}


class StationsTest(unittest.TestCase):
    def setUp(self):
        self.stations = match.Stations([
            channel("100", "Comedy Central", "COMEDY"), channel("100", "COMEDY CENTRAL HD", "COMEDYHD"),
            channel("200", "HBO East", "HBO"),
            channel("301", "News 12", "N12BX"), channel("302", "News 12", "N12LI"),
            channel("400", "CBS", "WJZDT"),
            channel("500", "USA Network", "USA"),
            channel("601", "Local A", "KAAADT"), channel("602", "KAAA", "KAAAHD"),
            channel("700", "WPTV", "WPTV-DT"),
            channel("800", "Comedy.TV", "COMTV"),
            channel("", "No Station", "NOPE"),
        ])

    def test_name(self):
        for name in ("US| COMEDY CENTRAL FHD", "[US] Comedy Central", "US - Comedy Central HD", "Comedy Central"):
            self.assertEqual(self.stations.find(name), ("100", "name"), name)
        self.assertEqual(self.stations.find("US| HBO HD"), ("200", "name"))
        for name in ("Comedy Centrl", "No Station", "", "US|", "HD"):
            self.assertIsNone(self.stations.find(name), name)

    def test_regions_stay_apart(self):
        for name in ("US| COMEDY CENTRAL WEST", "US| HBO WEST HD", "HBO Pacific", "HBO West (HBO)"):
            self.assertIsNone(self.stations.find(name), name)
        self.assertIsNone(self.stations.find("HBO West", call_sign="HBO"))
        # "Central" is dropped from the name as a region: what is left must not become Comedy.TV.
        self.assertNotEqual(self.stations.find("Comedy Central East"), ("800", "name"))

    def test_two_stations_are_no_match(self):
        self.assertIsNone(self.stations.find("News 12"))
        self.assertEqual(self.stations.find("News 12", call_sign="N12LI"), ("302", "name"))
        # Two stations share the call sign: the name, a weaker step, is not asked.
        self.assertIsNone(self.stations.find("Local A", call_sign="KAAA"))

    def test_country(self):
        self.assertIsNone(self.stations.find("UK| Comedy Central"))
        self.assertIsNone(self.stations.find("Comedy Central", "UK ENTERTAINMENT"))
        self.assertIsNone(self.stations.find("UK| Anything", call_sign="COMEDY"))
        self.assertEqual(self.stations.find("UK| Comedy Central", station_id="100"), ("100", "id"))
        self.assertEqual(self.stations.find("UK| Comedy Central", allowed={"GBR"}), ("100", "name"))
        marked = match.Stations([channel("1", "UK| Comedy Central")])
        self.assertIsNone(marked.find("US| Comedy Central"))
        self.assertIsNone(marked.find("Comedy Central"))

    def test_bare_networks(self):
        names = ["ABC", "CBS", "NBC", "FOX", "PBS", "CW", "The CW", "MyNetworkTV", "My Network TV", "Ion",
                 "Ion Television", "Telemundo", "Univision", "UniMás", "FOX 5"]
        stations = match.Stations([channel(str(i), n) for i, n in enumerate(names, 1)])
        for i, name in enumerate(names, 1):
            self.assertIsNone(match.Stations([channel("1", name)]).find("US| %s HD" % name), name)
            self.assertEqual(stations.find(name, station_id=str(i)), (str(i), "id"))
        self.assertIsNone(self.stations.find("US| CBS HD"))

    def test_call_sign(self):
        for name in ("US| CBS (WJZ) HD", "US| WJZ", "[US] WJZ", "CBS Baltimore WJZ-TV", "CBS (WJZ-DT)"):
            self.assertEqual(self.stations.find(name), ("400", "name"), name)
        self.assertEqual(self.stations.find("CBS", call_sign="WJZ-DT"), ("400", "name"))
        self.assertEqual(self.stations.find("NBC West Palm Beach (WPTV)"), ("700", "name"))
        self.assertIsNone(self.stations.find("US| CBS (WXXX)"))
        self.assertIsNone(self.stations.find("Comedy Central (WXXX)"))
        self.assertIsNone(self.stations.find("CBS (WJZ)", call_sign="WPTV"))

    def test_a_country_in_parentheses_is_no_call_sign(self):
        self.assertIsNone(self.stations.find("FOX NEWS (USA)"))
        self.assertEqual(self.stations.find("USA", call_sign="USA"), ("500", "name"))

    def test_short_call_signs_keep_their_letters(self):
        stations = match.Stations([channel("1", "Music", "MTV"), channel("2", "Home", "HGTV")])
        self.assertEqual(stations.find("x", call_sign="MTVHD"), ("1", "name"))
        self.assertIsNone(stations.find("x", call_sign="HG"))

    def test_other_scripts_are_not_reduced_to_their_digits(self):
        self.assertIsNone(match.Stations([channel("1", "Канал 1")]).find("قناة 1"))


class ChannelKeyTest(unittest.TestCase):
    def key(self, name, group="", allowed=US):
        return match.channel_key(name, group, allowed)

    def test_equal(self):
        for a, b in [("US| ESPN HD", "ESPN"), ("[US] ESPN 2", "ESPN2 FHD"), ("US| CBS (WJZ) HD", "WJZ-DT"),
                     ("HBO", "HBO East")]:
            self.assertIsNotNone(self.key(a), a)
            self.assertEqual(self.key(a), self.key(b))
            hash(self.key(a))

    def test_different(self):
        for a, b in [("ESPN East", "ESPN West"), ("ESPN", "ESPN 2"), ("CBS (WJZ)", "CBS (WCBS)"),
                     ("ESPN (SPANISH)", "TNT (SPANISH)"), ("Comedy Central East", "Comedy.TV")]:
            self.assertNotEqual(self.key(a), self.key(b))

    def test_none(self):
        for name, group in [("US| CBS HD", ""), ("FOX", ""), ("UK| Sky News", ""), ("Sky News", "UK NEWS"),
                            ("UK| X (WJZ)", ""), ("", ""), ("Канал 1", "")]:
            self.assertIsNone(self.key(name, group), name)
        self.assertIsNotNone(self.key("UK| Sky News", allowed={"GBR"}))


def airing(title="", subtitle="", start=1000, program_id="", station="", name="", group=""):
    return types.SimpleNamespace(start=start, title=title, subtitle=subtitle, program_id=program_id,
                                 station=station, channel_key=match.channel_key(name, group, US))


class SameAiringTest(unittest.TestCase):
    def check(self, want, a, b):
        a, b = airing(**a), airing(**b)
        self.assertIs(match.same_airing(a, b), want)
        self.assertIs(match.same_airing(b, a), want)

    def matchup(self, want, a, b, title="NFL Football"):
        self.check(want, dict(title=title, subtitle=a), dict(title=title, subtitle=b))

    def test_matchups(self):
        self.matchup(False, "Ravens at Bills", "Jets at Dolphins")
        self.matchup(True, "Ravens at Bills", "Baltimore Ravens at Buffalo Bills")
        self.matchup(True, "Ravens at Bills", "Buffalo Bills vs. Baltimore Ravens")
        self.matchup(False, "Kansas at Duke", "Arkansas at Duke", "College Basketball")
        self.matchup(False, "Спартак 2 vs Динамо 1", "Зенит 2 vs Рубин 1")

    def test_no_subtitle_on_bare_networks(self):
        self.check(False, dict(title="NFL Football", name="CBS"), dict(title="NFL Football", name="FOX"))
        self.check(False, dict(title="NFL Football", name="CBS"), dict(title="NFL Football", name="CBS"))

    def test_title_and_subtitle(self):
        self.check(True, dict(title="Pokémon: Go!", subtitle="The End"), dict(title="POKEMON GO", subtitle="the end."))
        self.check(True, dict(title="Grey's Anatomy", subtitle="One"),
                   dict(title="Grey\u2019s Anatomy", subtitle="One"))
        self.check(False, dict(title="News", subtitle="11/2"), dict(title="News", subtitle="1/12"))
        self.check(False, dict(title="!!!", subtitle="One"), dict(title="???", subtitle="One"))
        self.check(False, dict(title="News", subtitle="!"), dict(title="News", subtitle="?"))
        self.check(False, dict(title="Новости 24", subtitle="1"), dict(title="Вести 24", subtitle="1"))
        self.check(False, dict(title=None, subtitle=None), dict(title=None, subtitle=None))

    def test_start(self):
        for start, want in ((1300, True), (1301, False)):
            self.check(want, dict(title="A", subtitle="B"), dict(title="A", subtitle="B", start=start))
            self.check(want, dict(program_id="EP1"), dict(program_id="EP1", start=start))

    def test_program_id(self):
        self.check(True, dict(title="A", program_id="EP1"), dict(title="B", program_id="EP1"))
        self.check(False, dict(title="A"), dict(title="B"))

    def test_title_and_channel(self):
        t = "SportsCenter"
        self.check(True, dict(title=t, name="US| ESPN HD"), dict(title=t, name="ESPN"))
        self.check(False, dict(title=t, name="ESPN East"), dict(title=t, name="ESPN West"))
        self.check(True, dict(title=t, station="1", name="ESPN"), dict(title=t, name="ESPN"))
        self.check(True, dict(title=t, station="1", name="CBS"), dict(title=t, station="1", name="FOX"))
        self.check(False, dict(title=t, station="1", name="ESPN"), dict(title=t, station="2", name="ESPN"))
        self.check(False, dict(title="", station="1"), dict(title="", station="1"))


if __name__ == "__main__":
    unittest.main()
