import random
import types
import unittest
from unittest import mock

from app.guide import match


def is_filler(title, names, subtitle=""):
    return match.is_filler_keys(title, match.name_keys(names), subtitle)


class FillerTest(unittest.TestCase):
    def test_filler(self):
        for title, names in [
            ("US: FOX Sports 1 FHD @ 11PM", ["US: FOX Sports 1 FHD"]),
            ("Fox Sports 1 11:00 PM", ["FOX SPORTS 1 HD"]),
            ("FOX Sports 1 - 23:00", ["FOX SPORTS 1 HD"]),
            ("No event scheduled", []),
            ("No game today", []),
            ("Up next: Late Show", []),
            ("3:00 PM PST / 6:00 PM EST: Spurs at Celtics", []),
            ("Sat 5:00 PM PST / 8:00 PM EST: UFC 335", []),
        ]:
            self.assertTrue(is_filler(title, names), title)

    def test_episode_name_makes_it_a_program(self):
        names = ["US| Baywatch HD"]
        for subtitle in ("Rescue Bay", "S05E03", "Part 1", "24"):
            self.assertFalse(is_filler("Baywatch", names, subtitle), subtitle)
        for subtitle in ("", None, "Baywatch", "Baywatch FHD @ 11PM", "11PM", "11:00 PM", "@ 11 PM", "23:00",
                         "11:00 PM - 12:00 AM", "11PM-12AM", "Live", "HD", "No event scheduled",
                         "http://host.example/live/someuser/somepass/5.ts"):
            self.assertTrue(is_filler("Baywatch", names, subtitle), subtitle)
        self.assertTrue(is_filler("No event scheduled", names, "Check back later"))

    def test_alternate_feed_filler(self):
        self.assertTrue(is_filler("ESPN Alt @ 11PM", ["US| ESPN ALT HD"]))
        self.assertTrue(is_filler("MTV Live", ["MTV Live HD"]))

    def test_dash_needs_a_clock(self):
        self.assertFalse(is_filler("Survivor - 12", ["Survivor"]))
        self.assertTrue(is_filler("Fox Sports 1 - 11:00 PM", ["Fox Sports 1"]))
        self.assertTrue(is_filler("Fox Sports 1 @ 11", ["Fox Sports 1"]))

    def test_real_programs(self):
        for title, names in [
            ("CNN Newsroom", ["CNN"]),
            ("FOX Sports 2 @ 11PM", ["FOX Sports 1"]),
            ("Dateline", []),
            ("", ["CNN"]),
        ]:
            self.assertFalse(is_filler(title, names), title)


US = {"USA"}


def random_names(rnd):
    """Channel names, and titles that are near them, as providers write them."""
    prefixes = ["", "", "US| ", "UK: ", "[VIP] ", "4K| ", "ES - ", "US VIP| ", "\U0001F1FA\U0001F1F8 ", "AR| "]
    words = ["Fox", "Sports", "1", "2", "News", "Télé", "Ñandú", "Straße", "ＮＨＫ", "ﬁlm", "Σπορ", "Новости", "A&E",
             "Disney+", "E!", "Comedy", "Central", "The", "TV", "Channel", "Network", "Raccoon", "Cat", "and", "Plus",
             "MTV", "Live", "Alt", "Œuvre", "Mañana", "WJZ-DT", "13.2", "ESPN2"]
    tails = ["", "", " HD", " FHD", " 4K", " RAW", " East", " West", " (Pacific)", " ᴿᴬᵂ", " HEVC"]
    times = ["", "", " @ 11PM", " - 9:30 pm", " 11:00", " 10PM", " @ 7", "  -  12:00 AM", " – 8 p.m."]

    def name():
        return rnd.choice(prefixes) + " ".join(rnd.choice(words) for _ in range(rnd.randint(1, 3))) + rnd.choice(tails)
    names = [name() for _ in range(rnd.randint(1, 3))]
    base = rnd.choice(names + [name()])
    shape = rnd.choice([str.upper, str.lower, str.title, lambda t: t, lambda t: t.replace(" ", ""),
                        lambda t: t.replace(" ", "  ")])
    title = shape(rnd.choice(["", "", "", "The ", "Live: "]) + base) + rnd.choice(times)
    return names, title, rnd.choice(["", "", "Pilot", "11:00 PM", base, "S01E02", "Up next"])


class FillerShortcutTest(unittest.TestCase):
    def test_same_answers_as_without_it(self):
        """The word check before describe never changes an answer."""
        class Every(frozenset):
            def isdisjoint(self, other):
                return False
        rnd, cases = random.Random(20261207), []
        for _ in range(20000):
            names, title, subtitle = random_names(rnd)
            cases.append((title, match.name_keys(names), subtitle))
        with mock.patch.object(match, "_starts", lambda keys: Every()):
            before = [match.is_filler_keys(*case) for case in cases]
        self.assertEqual([match.is_filler_keys(*case) for case in cases], before)
        self.assertGreater(sum(before), 2000)       # both answers are well covered
        self.assertGreater(len(before) - sum(before), 2000)

    def test_a_title_without_a_word_of_the_name_is_not_described(self):
        keys = match.name_keys(["US| Raccoon Network HD"])
        match._compact_region.cache_clear()
        with mock.patch.object(match.backups, "describe", wraps=match.backups.describe) as describe:
            self.assertFalse(match.is_filler_keys("Badger Hour 12", keys))
            self.assertEqual(describe.call_count, 0)
            self.assertTrue(match.is_filler_keys("RACCOON NETWORK @ 11PM", keys))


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
        for group in ("TV SHOWS", "CW AFFILIATES", "INDIANA LOCALS", "ROMANCE", "", None):
            self.assertIsNone(match.country("CNN", group), group)

    def test_group_names(self):
        for group, want in [
            ("UNITED KINGDOM", "GBR"), ("UK SPORTS", "GBR"), ("SOUTH KOREA | NEWS", "KOR"), ("[FR] Cinéma", "FRA"),
            ("U.S. Sports", "USA"), ("NIGERIA", "NGA"), ("NIGER", "NER"), ("Dominican Republic", "DOM"),
            ("Dominica", "DMA"), ("Côte d'Ivoire", "CIV"), ("Ivory Coast", "CIV"), ("The Netherlands", "NLD"),
            ("Trinidad & Tobago", "TTO"), ("St. Lucia", "LCA"), ("US Virgin Islands", "VIR"), ("Türkiye", "TUR"),
        ]:
            self.assertEqual(match.country("CNN", group), want, group)

    def test_country_at_the_end_of_a_group_or_in_brackets(self):
        stations = match.Stations([channel("200", "ESPN", "ESPN")])
        for group, want in [
            ("Sports (UK)", "GBR"), ("Sports | UK", "GBR"), ("Sports UK", "GBR"), ("Sky UK HD", "GBR"),
            ("SPORTS | UK | VIP", "GBR"), ("Sports - Australia", "AUS"), ("DAZN Germany", "DEU"), ("BeIN France", "FRA"),
            ("Sports | New Zealand", "NZL"), ("Sports GER", "DEU"), ("Sports [CAN] 4K", "CAN"), ("News in Canada", "CAN"),
            ("Sports (AU)", "AUS"), ("Sports | DE", "DEU"), ("Sports - au", "AUS"), ("Sports: CA", "CAN"),
            ("Sports (AU HD)", "AUS"), ("Sports | IT", "ITA"), ("Sports (NO)", "NOR"), ("Sports (UK only)", "GBR"),
            ("Sports (Sky Germany)", "DEU"), ("Sports " + UK_FLAG, "GBR"), ("Sports UK 2", "GBR"),
            ("Sports | Latin America", match.REGIONAL), ("Music African", match.REGIONAL),
        ]:
            self.assertEqual(match.country("ESPN", group), want, group)
            self.assertIsNone(stations.find("ESPN", group), group)
            self.assertIsNone(match.channel_key("ESPN", group, US), group)
            self.assertEqual(match.country("US| ESPN", group), "USA", group)     # what the name says comes first
            self.assertEqual(stations.find("US| ESPN", group), ("200", "name"), group)
        self.assertIsNone(stations.find("ESPN", "Sports (US/UK)"))

    def test_every_country_in_a_leading_bracket(self):
        stations = match.Stations([channel("200", "ESPN", "ESPN")])
        for group, more in [("[US/UK] Sports", "GBR"), ("[US/CA Sports]", "CAN"), ("(USA, Canada) Sports", "CAN"),
                            ("VIP [US | CA] Sports", "CAN"), ("[US & UK]", "GBR"), ("{US HD/UK HD} Sports", "GBR"),
                            ("[US/Latin America]", match.REGIONAL), ("[US/UK", "GBR"),
                            ("[HD] [US/UK] Sports", "GBR"), ("(VIP) (4K) {US, CA} Sports", "CAN")]:
            self.assertEqual(match.marks("ESPN", group), {"USA", more}, group)
            self.assertEqual(match.country("ESPN", group), "USA", group)
            self.assertIsNone(stations.find("ESPN", group), group)
            self.assertIsNone(match.channel_key("ESPN", group, US), group)
            self.assertEqual(stations.find("ESPN", group, allowed={"USA", more}), ("200", "name"), group)
            self.assertEqual(stations.find("US| ESPN", group), ("200", "name"), group)
        for group in ("[US] Sports", "[US] Sports [UK]", "[US CA] Locals", "[US/HD] Sports", "[US/Sports]", "US [UK]",
                      "(US & more)", "[U.S.] Sports", "[HD] US [UK]", "[HD/UHD] [US] Sports"):
            self.assertEqual(match.marks("ESPN", group), {"USA"}, group)
        for group, want in [("[Trinidad & Tobago]", "TTO"), ("[UK/UK] Sports", "GBR"), ("[Bosnia & Herzegovina]", "BIH")]:
            self.assertEqual(match.marks("ESPN", group), {want}, group)

    def test_every_country_in_a_trailing_bracket(self):
        """"&" and "+" join two countries as "/" does, but only when each piece is one ("AT&T" is no Austria)."""
        stations = match.Stations([channel("200", "ESPN", "ESPN")])
        for group in ("Sports [US & UK]", "Sports [US + UK]", "Sports [US/UK]"):
            self.assertEqual(match.marks("ESPN", group), {"USA", "GBR"}, group)
            self.assertIsNone(stations.find("ESPN", group, allowed={"GBR"}), group)
            self.assertEqual(stations.find("ESPN", group, allowed={"USA", "GBR"}), ("200", "name"), group)
        for group, want in (("News [AT&T]", set()), ("Movies [A&E]", set()), ("Kids [Tom & Jerry]", set()),
                            ("Sports [Trinidad & Tobago]", {"TTO"}), ("Sports [UK & Ireland]", {"GBR", "IRL"})):
            self.assertEqual(match.marks("ESPN", group), want, group)

    def test_ordinary_groups_still_match(self):
        stations = match.Stations([channel("200", "ESPN", "ESPN")])
        for group in ("USA | Sports", "Sports US", "US Locals", "Kids", "Sports | US", "Sports (US)", "Sports (USA)",
                      "Sports USA", "Sports - United States", "USA", "Sports " + US_FLAG, "US| SPORTS HD", "Sports", "PPV",
                      "Movies Drive-In", "DIY How-To", "Plug - In", "Sports to Be In", "What Is It", "Sports (no ads)",
                      "Locals New Mexico", "Locals - New Jersey", "Sports New England", "US Locals Georgia",
                      "PPV Events EST", "PPV (ET)", "Events | EST", "Documentary | Nat Geo", "Radio | SXM", "NCAA MAC",
                      "Music & TV", "Movies (TV)", "Sports (HD)", "24/7", "Big Ten | BTN", "Locals CW", "Sports AU",
                      "Entertainment", "News", "Family | Kids", "NFL", "MLB Teams", "A&E / Lifetime", "()", "|", ""):
            self.assertEqual(stations.find("ESPN", group), ("200", "name"), group)
            self.assertIsNotNone(match.channel_key("ESPN", group, US), group)

    def test_ordinary_word_first_in_a_group_is_no_country(self):
        stations = match.Stations([channel("200", "ESPN", "ESPN")])
        for group in ("In the News", "My Channels", "It Takes Two", "Do It Yourself", "No Ads", "Me TV", "in | news"):
            self.assertEqual(stations.find("ESPN", group), ("200", "name"), group)
            self.assertIsNone(match.country("ESPN", group), group)
        for group, want in (("IN | News", "IND"), ("IN", "IND"), ("India", "IND"), ("NO: Sports", "NOR"),
                            ("IT", "ITA"), ("MY | Astro", "MYS"), ("VIP IN | News", "IND")):
            self.assertEqual(match.country("ESPN", group), want, group)

    def test_prefix_is_read_like_a_group(self):
        for name, want in [
            ("UK VIP| Comedy Central", "GBR"), ("[GERMANY HD] Comedy Central", "DEU"), ("US VIP| ESPN", "USA"),
            ("UNITED KINGDOM\u2502 Sky News", "GBR"), ("[UK VIP] Sky News", "GBR"), ("|SOUTH KOREA| KBS", "KOR"),
            ("NFL TEAMS| Ravens", None), ("[HD] ESPN", None), ("VIP| ESPN", None), ("ESPN | UK", None),
            ("GERMANY: RTL", None), ("UK VIP: Sky News", None),
        ]:
            self.assertEqual(match.country(name, ""), want, name)

    def test_quality_words_and_flags(self):
        for prefix in ("VIP UK|", "HD UK|", "4K UK|", "[HD] UK|", "[VIP] UK|", "VIP: UK|", "VIP| UK|", UK_FLAG,
                       UK_FLAG + "|", ENGLAND_FLAG):
            self.assertEqual(match.country(prefix + " X", ""), "GBR", prefix)
        for group, want in [
            (UK_FLAG + " SPORTS", "GBR"), ("VIP | UK", "GBR"), ("4K UK SPORTS", "GBR"), ("German", "DEU"),
            ("DUTCH NEWS", "NLD"), ("French", "FRA"), ("Polish", "POL"), ("Turkish", "TUR"), ("Deutschland", "DEU"),
            ("Italia", "ITA"), ("Polska", "POL"), ("BRASIL", "BRA"), ("French Guiana", "GUF"),
            ("English", None), ("Spanish", None), ("VIP", None),
        ] + [(g, match.REGIONAL) for g in ("EU", "EUROPE", "BALKAN", "ASIA", "CARIBBEAN", "BENELUX", "MENA", "LAT")]:
            self.assertEqual(match.country("X", group), want, group)
        self.assertIsNone(match.country("Ravens at Bills | X", ""))      # "at" is not Austria

    def test_provider_codes(self):
        for code, want in [("GER", "DEU"), ("NED", "NLD"), ("HOL", "NLD"), ("POR", "PRT"), ("SUI", "CHE"),
                           ("DEN", "DNK"), ("GRE", "GRC"), ("CRO", "HRV"), ("BUL", "BGR")]:
            for name in ("%s| X", "%s: X", "[%s] X", "%s - X", "%s HD| X"):
                self.assertEqual(match.country(name % code, ""), want, name % code)
            self.assertEqual(match.country("X", code + " SPORTS"), want)

    def test_regional_marks(self):
        for mark in ("EX-YU", "EXYU", "LATAM", "LATINO", "ARAB", "ARABIC", "AFR", "AFRICA", "NORDIC", "SCANDINAVIA"):
            for name in ("%s| X", "%s HD| X", "[%s] X", "%s: X", "%s - X"):
                self.assertEqual(match.country(name % mark, ""), match.REGIONAL, name % mark)
            self.assertEqual(match.country("X", mark + " SPORTS"), match.REGIONAL)
        self.assertEqual(match.country("X", "SOUTH AFRICA"), "ZAF")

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


UK_FLAG, US_FLAG, ENGLAND_FLAG = (
    "\U0001F1EC\U0001F1E7", "\U0001F1FA\U0001F1F8",
    "\U0001F3F4\U000E0067\U000E0062\U000E0065\U000E006E\U000E0067\U000E007F")
FOREIGN_PREFIXES = [
    "VIP UK|", "HD UK|", "4K UK|", "[HD] UK|", "[VIP] UK|", "VIP: UK|", "UKHD|", "UK4K|", UK_FLAG, UK_FLAG + "|",
    ENGLAND_FLAG, "GERMAN|", "DUTCH|", "FRENCH|", "POLISH|", "TURKISH|", "DEUTSCHLAND|", "ITALIA|", "POLSKA|",
    "BRASIL|", "EU|", "EUROPE|", "BALKAN|", "ASIA|", "CARIBBEAN|", "BENELUX|", "MENA|", "LAT|"]
UNKNOWN_PREFIXES = ["XYZ|", "[XYZ]", "XYZ:", "XYZ -", "US| XYZ|", "US XYZ|", "ENG|", "SPANISH|", "UKHD|",
                    "\u0395\u039b\u039b\u0391\u0394\u0391|", "A PREFIX LONGER THAN TWENTY LETTERS|"]
HARMLESS_PREFIXES = ["US|", "US VIP|", "VIP US|", "[HD] US|", "VIP| US|", "VIP|", "4K|", "NFL|", "NFL TEAMS|", "|US|",
                     "US| NEWS|", "US NEWS & SPORTS|", "US: ", "US -", "TV|", US_FLAG, US_FLAG + " US|"]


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

    def test_provider_country_marks_match_nothing(self):
        for mark in ("GER|", "UK VIP|", "[GERMANY HD]", "LATAM|", "ARAB:", "EXYU:", "EX-YU|"):
            self.assertIsNone(self.stations.find(mark + " Comedy Central"), mark)
            self.assertIsNone(self.stations.find(mark + " CBS (WJZ)"), mark)
            self.assertIsNone(match.channel_key(mark + " Comedy Central", "", US), mark)
            self.assertEqual(self.stations.find(mark + " Comedy Central", station_id="100"), ("100", "id"))
        for mark in ("US VIP|", "VIP|", "NFL|", "4K|"):
            self.assertEqual(self.stations.find(mark + " Comedy Central"), ("100", "name"), mark)

    def test_prefixes(self):
        for prefix in FOREIGN_PREFIXES + UNKNOWN_PREFIXES:
            for name in (" Comedy Central", " CBS (WJZ)"):
                self.assertIsNone(self.stations.find(prefix + name), prefix + name)
            self.assertIsNone(self.stations.find(prefix + " Comedy Central", call_sign="COMEDY"), prefix)
            self.assertEqual(self.stations.find(prefix + " Comedy Central", station_id="100"), ("100", "id"))
        for prefix in HARMLESS_PREFIXES:
            self.assertEqual(self.stations.find(prefix + " Comedy Central"), ("100", "name"), prefix)
            self.assertEqual(self.stations.find(prefix + " CBS (WJZ)"), ("400", "name"), prefix)

    def test_prefixes_of_the_stations_own_name(self):
        for prefix in FOREIGN_PREFIXES + UNKNOWN_PREFIXES:
            stations = match.Stations([channel("1", prefix + " Comedy Central", "COMEDY")])
            self.assertIsNone(stations.find("Comedy Central"), prefix)
            self.assertIsNone(stations.find("Comedy Central", call_sign="COMEDY"), prefix)
        for prefix in HARMLESS_PREFIXES:
            self.assertEqual(match.Stations([channel("1", prefix + " Comedy Central")]).find("Comedy Central"),
                             ("1", "name"), prefix)

    def test_contradicting_call_sign(self):
        stations = match.Stations([channel("1", "News 12", "N12LI"), channel("2", "HBO", "HBO"), channel("3", "Cozi")])
        self.assertIsNone(stations.find("News 12", call_sign="N12WP"))
        self.assertIsNone(stations.find("HBO", call_sign="HBOW"))
        self.assertIsNone(stations.find("HBO", call_sign="CBS"))
        self.assertEqual(stations.find("HBO"), ("2", "name"))
        self.assertEqual(stations.find("HBO", call_sign="HBOHD"), ("2", "name"))
        self.assertEqual(stations.find("Cozi", call_sign="COZI"), ("3", "name"))

    def test_subchannel_written_apart(self):
        main, second = channel("1", "CBS", "WJZDT"), channel("2", "Start TV", "WJZDT2")
        for name in ("WJZ-DT 2", "WJZ-TV 2", "WJZ-DT.2", "WJZ-DT-2", "Start TV WJZ-TV 13.2", "CBS (WJZ) 13.2",
                     "13.2 CBS (WJZ)", "CBS (WJZ) HD 2", "CBS (WJZDT) 2", "CBS (WJZ) DT2"):
            self.assertIsNone(match.Stations([main]).find(name), name)
            self.assertEqual(match.Stations([main, second]).find(name), ("2", "name"), name)
            self.assertNotEqual(match.channel_key(name, "", US), match.channel_key("WJZ", "", US), name)
        for name in ("WJZ-TV 13.1", "CBS (WJZ) 13.1", "CBS 13 (WJZ)", "CBS (WJZ) 1080", "CBS (WJZ) 4K", "WJZ-DT 1"):
            self.assertEqual(match.Stations([main, second]).find(name), ("1", "name"), name)

    def test_networks_with_a_country_or_quality_word(self):
        for name in ("CBS US", "FOX (USA)", "CBS HQ", "US CBS", "FOX 5 USA HD", "CBS United States", "My TV US"):
            self.assertIsNone(match.Stations([channel("1", name)]).find(name), name)
            self.assertIsNone(match.channel_key(name, "", US), name)
        for name in ("FOX News", "CBS News US", "PBS Kids", "ION Plus", "USA Network", "USA"):
            self.assertEqual(match.Stations([channel("1", name)]).find(name), ("1", "name"), name)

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

    def test_subchannels(self):
        main, second = channel("1", "CBS", "WJZDT"), channel("2", "Start TV", "WJZDT2")
        for name in ("CBS (WJZ)", "CBS (WJZ-TV)", "CBS (WJZDT)", "CBS (WJZDT1)", "CBS (WJZ-DT1)", "WJZ-DT1"):
            self.assertEqual(match.Stations([main, second]).find(name), ("1", "name"), name)
            self.assertIsNone(match.Stations([second]).find(name), name)
        for name in ("Start (WJZ-DT2)", "Start (WJZDT2)", "Start WJZ-DT2", "Start (WJZ-2)"):
            self.assertEqual(match.Stations([main, second]).find(name), ("2", "name"), name)
            self.assertIsNone(match.Stations([main]).find(name), name)
        self.assertEqual(match.Stations([main, second]).find("x", call_sign="WJZ-DT2"), ("2", "name"))
        self.assertEqual(match.Stations([channel("1", "CBS", "WJZDT1")]).find("CBS (WJZ)"), ("1", "name"))

    def test_other_codes_in_parentheses_are_part_of_the_name(self):
        stations = match.Stations([channel("1", "MLB Network", "MLBHD"), channel("2", "CNN", "CNN"),
                                   channel("3", "Fox Deportes (SPANISH)", "FOXD")])
        for name in ("US| ORIOLES (MLB)", "Airport (CNN)"):
            self.assertIsNone(stations.find(name), name)
        self.assertEqual(stations.find("US| FOX DEPORTES (SPANISH) HD"), ("3", "name"))
        self.assertEqual(stations.find("Orioles", call_sign="MLB"), ("1", "name"))

    def test_a_country_in_parentheses_is_no_call_sign(self):
        self.assertIsNone(self.stations.find("FOX NEWS (USA)"))
        self.assertEqual(self.stations.find("USA", call_sign="USA"), ("500", "name"))

    def test_short_call_signs_keep_their_letters(self):
        stations = match.Stations([channel("1", "Music", "MTV"), channel("2", "Home", "HGTV")])
        self.assertEqual(stations.find("x", call_sign="MTVHD"), ("1", "name"))
        self.assertIsNone(stations.find("x", call_sign="HG"))

    def test_alternate_feeds_and_live_channels(self):
        main = [channel("1", "ESPN", "ESPN"), channel("2", "MTV", "MTV"), channel("3", "CBS", "WJZDT"),
                channel("4", "ESPN2", "ESPN2"), channel("5", "FOX 5"), channel("6", "Bally Sports Ohio", "BSOH")]
        for name in ("ESPN Alt", "ESPN (ALT)", "ESPN ALT 2", "ESPN ALT2", "ESPN 2 Alt", "US| ESPN ALT HD", "ESPN-ALT",
                     "ESPN_ALT", "ESPN [Alt]", "ALT| ESPN", "ESPN Alternate", "ESPN Live", "MTV Live", "MTV LIVE HD",
                     "Bally Sports Ohio Alt", "CBS (WJZ) ALT", "CBS (ALT) (WJZ)", "WJZ Alt", "WJZ-DT (Alternate)",
                     "FOX 5 Alt", "Alt", "Live"):
            self.assertIsNone(match.Stations(main).find(name), name)
        for name, call_sign in (("ESPN Alt", "ESPN"), ("MTV Live", "MTV"), ("CBS ALT", "WJZ")):
            self.assertIsNone(match.Stations(main).find(name, call_sign=call_sign), name)
        for name, want in (("US| ESPN HD", "1"), ("ESPN 2 FHD", "4"), ("MTV", "2"), ("CBS (WJZ) HD", "3")):
            self.assertEqual(match.Stations(main).find(name), (want, "name"), name)
        both = match.Stations(main + [channel("11", "ESPN ALT"), channel("12", "MTV Live"), channel("13", "ESPN Alt 2"),
                                      channel("14", "ESPN2 Alt"), channel("15", "ABC News Live")])
        for name, want in (("US| ESPN (Alt) HD", "11"), ("ESPN", "1"), ("MTV LIVE FHD", "12"), ("MTV", "2"),
                           ("ESPN ALT2", "13"), ("ESPN2 ALT HD", "14"), ("US: ABC News Live HD", "15")):
            self.assertEqual(both.find(name), (want, "name"), name)
        self.assertIsNone(both.find("ABC News"))

    def test_alternate_feed_in_channels_dvr_is_not_the_main_one(self):
        alt = match.Stations([channel("1", "ESPN Alt", "ESPN"), channel("2", "WJZ Alt", "WJZDT")])
        self.assertIsNone(alt.find("ESPN"))
        self.assertIsNone(alt.find("CBS (WJZ)"))
        self.assertEqual(alt.find("CBS (WJZ) ALT"), ("2", "name"))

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

    def test_alternate_feeds_and_live_channels(self):
        names = ["ESPN", "ESPN Alt", "ESPN Alternate", "ESPN Live", "ESPN 2", "ESPN Alt 2", "ESPN 2 Alt", "ESPN Alt West",
                 "WJZ", "WJZ Alt", "WJZ Alt 2", "WJZ Live"]
        keys = {name: self.key(name) for name in names}
        self.assertNotIn(None, keys.values())
        self.assertEqual(len(set(keys.values())), len(names), keys)
        for a, b in (("ESPN Alt", "US| ESPN (ALT) HD"), ("ESPN Alt 2", "ESPN ALT2 FHD"), ("WJZ-TV Alt", "CBS (WJZ) ALT")):
            self.assertEqual(self.key(a), self.key(b))
        for name in ("CBS Alt", "FOX 5 Live", "CBS Alternate", "ABC ALT 2", "Alt", "Live HD"):     # no city, no channel
            self.assertIsNone(self.key(name), name)

    def test_subchannels(self):
        for name in ("CBS (WJZ)", "WJZ-TV", "X (WJZDT)", "X (WJZDT1)", "WJZ-DT1"):
            self.assertEqual(self.key(name), self.key("WJZ"), name)
        self.assertEqual(self.key("X (WJZDT2)"), self.key("WJZ-DT2"))
        self.assertNotEqual(self.key("WJZ-DT2"), self.key("WJZ"))
        self.assertNotEqual(self.key("WJZ-DT2"), self.key("WJZ-DT3"))

    def test_words_shaped_like_call_signs(self):
        for code in ("WEST", "WNBA", "KIDS", "CNN"):
            self.assertNotEqual(self.key("Aces (%s)" % code), self.key("Liberty (%s)" % code), code)

    def test_unknown_prefixes_stay_in_the_key(self):
        for name in ("Comedy Central", "CBS (WJZ)"):
            for prefix in FOREIGN_PREFIXES + UNKNOWN_PREFIXES:
                self.assertNotEqual(self.key(prefix + " " + name), self.key(name), prefix)
            for prefix in HARMLESS_PREFIXES:
                self.assertEqual(self.key(prefix + " " + name), self.key(name), prefix)
        self.assertIsNotNone(self.key("XYZ| ESPN"))
        self.assertEqual(self.key("XYZ| ESPN HD"), self.key("XYZ| ESPN"))
        self.assertIsNone(self.key("NEWS UK| ESPN"))
        self.key("X|" * 5000)                                 # no RecursionError
        for name in ("XYZ| FOX", "[XYZ] US| CBS HD"):         # still a network with another game in every city
            self.assertIsNone(self.key(name), name)

    def test_none(self):
        for name, group in [("US| CBS HD", ""), ("FOX", ""), ("UK| Sky News", ""), ("Sky News", "UK NEWS"),
                            ("UK| X (WJZ)", ""), ("", ""), ("Канал 1", "")]:
            self.assertIsNone(self.key(name, group), name)
        self.assertIsNotNone(self.key("UK| Sky News", allowed={"GBR"}))


def airing(title="", subtitle="", start=1000, program_id="", station="", name="", group="", allowed=US):
    return types.SimpleNamespace(start=start, title=title, subtitle=subtitle, program_id=program_id, station=station,
                                 channel_key=match.channel_key(name, group, allowed),
                                 countries=match.countries(name, group, allowed))


class SameAiringTest(unittest.TestCase):
    def check(self, want, a, b):
        a, b = airing(**a), airing(**b)
        self.assertIs(match.same_airing(a, b), want)
        self.assertIs(match.same_airing(b, a), want)

    def test_two_episode_numbers_are_two_episodes(self):
        """Numbers from the guides' episode-num, not the subtitle: a part both know that differs is another episode."""
        for want, x, y in ((False, "1.4", "1.5"), (False, ".4", "2.5"), (False, "1.", "2.4"), (True, "1.4", "1.4"),
                           (True, "1.4", ""), (True, "1.", ".4"), (True, ".4", "1.4"),
                           # one feed counts seasons, the other numbers them by year: only the episode tells
                           (True, "42.180", "2026.180"), (False, "42.180", "2026.181"), (False, "2025.4", "2026.4")):
            a, b = airing(title="Cold Case", station="1"), airing(title="Cold Case", station="1")
            a.episode, b.episode = x, y
            with self.subTest(a=x, b=y):
                self.assertIs(match.same_airing(a, b), want)
                self.assertIs(match.same_airing(b, a), want)

    def test_channels_of_two_countries(self):
        for want, a, b in [(False, ("US| Comedy Central", ""), ("UK| Comedy Central", "")),
                           (False, ("Comedy Central", "US COMEDY"), ("Comedy Central", "UK COMEDY")),
                           (True, ("US| Comedy Central", ""), ("Comedy Central HD", "US COMEDY")),
                           (True, ("US| Comedy Central", ""), ("Comedy Central", "")),
                           (True, ("Comedy Central", ""), ("UK| Comedy Central", "")),
                           (True, ("US/UK| Comedy Central", ""), ("UK| Comedy Central", ""))]:
            with self.subTest(a=a, b=b):
                a, b = ({"title": "Cats", "name": name, "group": group, "allowed": {"USA", "GBR"}} for name, group in (a, b))
                self.check(want, a, b)
                self.check(True, {**a, "subtitle": "Pilot"}, {**b, "subtitle": "Pilot"})

    def matchup(self, want, a, b, title="NFL Football"):
        self.check(want, dict(title=title, subtitle=a), dict(title=title, subtitle=b))
        if want:
            self.assertIsNotNone(match.game_key(a))
            self.assertEqual(match.game_key(a), match.game_key(b))

    def test_matchups(self):
        self.matchup(False, "Ravens at Bills", "Jets at Dolphins")
        self.matchup(True, "Ravens at Bills", "Baltimore Ravens at Buffalo Bills")
        self.matchup(True, "Ravens at Bills", "Buffalo Bills vs. Baltimore Ravens")
        self.matchup(False, "Kansas at Duke", "Arkansas at Duke", "College Basketball")
        self.matchup(False, "Спартак 2 vs Динамо 1", "Зенит 2 vs Рубин 1")

    def test_college_games(self):
        for a, b in [
            ("Kansas at Iowa", "Kansas State at Iowa State"), ("Texas at Oklahoma", "Texas Tech at Oklahoma State"),
            ("Michigan at Ohio State", "Michigan State at Ohio"), ("Virginia at Duke", "West Virginia at Duke"),
            ("Miami at Florida", "Miami (OH) at Florida State"), ("Texas at LSU", "Texas A&M at LSU"),
            ("Washington at Duke", "George Washington at Duke"), ("Southern at Duke", "Georgia Southern at Duke"),
        ]:
            self.matchup(False, a, b, "College Football")
        self.matchup(True, "Kansas State at Iowa State", "Iowa State vs Kansas State", "College Football")
        self.matchup(True, "Miami (OH) at Duke", "Miami OH vs. Duke", "College Football")
        self.matchup(True, "Arsenal vs Chelsea", "Arsenal FC vs Chelsea FC", "Soccer")
        self.matchup(True, "Iowa State at Southern", "Southern vs Ames Iowa State", "College Football")

    def test_cities_with_a_school_word(self):
        self.matchup(True, "Yankees at Red Sox", "New York Yankees at Boston Red Sox", "MLB Baseball")
        for city, team in (("New York", "Jets"), ("New England", "Patriots"), ("New Orleans", "Saints"),
                           ("New Jersey", "Devils"), ("St. Louis", "Blues"), ("Saint Louis", "Blues"),
                           ("Golden State", "Warriors")):
            self.matchup(True, team + " at Bills", "Buffalo Bills vs. %s %s" % (city, team))
        for a, b in (("Mexico at UTEP", "New Mexico at UTEP"), ("Mexico at UTEP", "New Mexico State at UTEP"),
                     ("Kansas at Iowa", "Kansas State at Iowa"), ("Louis at Iowa", "St. Louis at Iowa"),
                     ("Aggies at UTEP", "New Mexico State Aggies at UTEP"), ("York at Duke", "New York at Duke"),
                     ("Tech at Duke", "New York Tech at Duke"), ("Bulldogs at Duke", "State Golden Bulldogs at Duke")):
            self.matchup(False, a, b, "College Basketball")

    def test_game_key_without_two_teams(self):
        for subtitle in (None, "", "Pilot", "FC at Cats"):
            self.assertIsNone(match.game_key(subtitle))

    def test_different_games_on_one_station(self):
        t, ravens, jets = "NFL Football", "Ravens at Bills", "Jets at Patriots"
        for same in (dict(station="1"), dict(name="ESPN"), dict(station="1", name="ESPN")):
            self.check(False, dict(title=t, subtitle=ravens, **same), dict(title=t, subtitle=jets, **same))
            self.check(True, dict(title=t, subtitle=ravens, **same), dict(title=t, **same))
            self.check(True, dict(title=t, subtitle=ravens, **same), dict(title=t, subtitle="Week 14", **same))
            self.check(True, dict(title=t, subtitle=ravens, program_id="EP1", **same),
                       dict(title=t, subtitle="BAL at BUF", program_id="EP1", **same))

    def test_one_game_written_two_ways_on_one_station(self):
        ways = ((True, "Ohio State at Michigan", "Ohio State Buckeyes at Michigan Wolverines"),
                (True, "Michigan vs. Ohio State", "Ohio State Buckeyes at Michigan Wolverines"),
                (True, "Ravens at Bills", "Ravens at Bills (Live)"),
                (True, "Ravens at Bills", "Ravens at Bills, Week 14"),
                (True, "Ravens at Bills", "Ravens at Bills - Sunday Night"),
                (True, "Ravens at Bills", "Ravens at Bills LIVE"),
                (True, "Ravens at Bills", "Baltimore Ravens at Buffalo Bills \u2013 Week 14 (Live) [HD]"),
                (True, "Ravens at Bills Week 14", "Bills vs Ravens (New)"),
                (True, "Kansas City at Denver", "Kansas City Chiefs at Denver Broncos"),
                (True, "Kansas at Iowa", "Kansas Jayhawks at Iowa Hawkeyes (Live)"),
                (False, "Kansas at Iowa", "Kansas State at Iowa State"),
                (False, "Kansas at Iowa", "Kansas State Wildcats at Iowa State Cyclones, Live"),
                (False, "Kansas Jayhawks at Iowa Hawkeyes", "Kansas State Wildcats at Iowa State Cyclones"),
                (False, "Boston at Iowa", "Boston College at Iowa"), (False, "Kansas at Iowa", "Kansas City at Iowa"),
                (False, "Michigan at Ohio", "Michigan at Ohio State Buckeyes"),
                (False, "New York Jets at Bills", "New York Giants at Bills"),
                (False, "Ravens at Bills (Live)", "Jets at Bills (Live)"), (False, "Ravens at Bills", "BAL at BUF"),
                (False, "Ravens at (Live)", "Jets at (Live)"),
                (False, "Arsenal at Chelsea (Women)", "Arsenal at Chelsea (Men)"),
                (False, "Arsenal at Chelsea (Women's) (Live)", "Arsenal at Chelsea, Men"),
                (True, "Arsenal at Chelsea (Women)", "Arsenal at Chelsea (Women) (Live)"),
                (True, "Arsenal at Chelsea", "Arsenal at Chelsea (Women)"))
        for want, a, b in ways:
            a, b = dict(title="Football", subtitle=a), dict(title="Football", subtitle=b)
            for same in (dict(station="1"), dict(name="ESPN")):
                with self.subTest(a=a, b=b):
                    self.check(want, {**a, **same}, {**b, **same})
        for _want, a, b in ways[:6]:
            a, b = dict(title="Football", subtitle=a), dict(title="Football", subtitle=b)
            for x, y in ((dict(station="1"), dict(station="2")), ({}, {}), (dict(name="ESPN"), dict(name="ESPN2"))):
                with self.subTest(a=a, b=b, x=x):
                    self.check(False, {**a, **x}, {**b, **y})

    def test_episodes_on_one_station(self):
        ways = ((False, "Episode one", "Episode two"), (False, "Finale, Part 1", "Finale, Part 2"),
                (False, "Finale", "Finale, Part 1"), (False, "Finale (1)", "Finale (2)"),
                (False, "A Day at the Zoo, Part 1", "A Day at the Zoo, Part 2"),
                (False, "Part 1: Cats at Dogs", "Part 2: Cats at Dogs"),
                (False, "A Day at the Zoo", "A Day at the Zoo, Part 1"),
                (False, "A Day at the Zoo (1)", "A Day at the Zoo (2)"),
                (False, "S05E03", "S05E04"), (False, "S05E03 Pilot", "S05E04 Pilot"), (False, "S05E03 Pilot", "S05E04"),
                (False, "S04E03", "S05E03"), (False, "S05E03 Cats at Dogs", "S05E04 Cats at Dogs"),
                (False, "Ep. 3", "Episode 4"), (False, "Pilot", "The Pilot"), (False, "Something New", "Something"),
                (False, "Saturday Night Live", "Saturday Night"), (False, "S05E03 Pilot", "S05E03 Finale"),
                (True, "Pilot", "S05E03 Pilot (New)"), (True, "Pilot", "S5 E3 - PILOT!"),
                (True, "Pilot", "Pilot (S05E03)"),
                (True, "Ep. 3: Pilot", "Pilot HD"), (True, "S05E03 Pilot", "Season 5, Episode 3: Pilot"),
                (True, "Ep. 3", "S05E03"), (True, "Le caf\u00e9", "LE CAFE [Live]"), (True, "Pilot", "Pilot - New"),
                (True, "S05E03", "Pilot"), (True, "(New)", "Pilot"), (True, "Live", "Pilot"), (True, "HD", "Week 14"),
                (True, "", "S05E03 Pilot"), (True, "Finale, Part 1", "S05E03 Finale, Part 1 (New, HD)"),
                (True, "A Day at the Zoo", "S05E03 A Day at the Zoo (New)"))
        for want, a, b in ways:
            a, b = dict(title="Show", subtitle=a), dict(title="Show", subtitle=b)
            for same in (dict(station="1"), dict(name="ESPN")):
                with self.subTest(a=a, b=b):
                    self.check(want, {**a, **same}, {**b, **same})
            self.check(True, dict(a, program_id="EP1"), dict(b, program_id="EP1"))

    def test_episodes_on_two_stations(self):
        """Only the same words, or the same mark, and not a note that any program can have."""
        for want, a, b in ((True, "S05E03", "s05e03"), (True, "Pilot (New)", "Pilot (new)"),
                           (False, "Pilot", "Pilot (New)"),
                           (False, "Pilot", "S05E03 Pilot"), (False, "Live", "Live"), (False, "(New)", "New"),
                           (False, "Week 14", "Week 14"), (False, "S05E03 Cats at Dogs", "S05E04 Cats at Dogs")):
            with self.subTest(a=a, b=b):
                self.check(want, dict(title="Show", subtitle=a, station="1"),
                           dict(title="Show", subtitle=b, station="2"))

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

    def test_two_program_ids(self):
        """Two ids say two programs, also on one station. Only what the subtitles say can make them one."""
        t = "Evening Mystery"
        for same in (dict(station="1"), dict(name="ESPN")):
            for want, a, b in ((False, "", ""), (False, "Pilot", ""), (False, "Pilot", "S05E03 Pilot (New)"),
                               (True, "Pilot", "Pilot"), (True, "Ravens at Bills", "Baltimore Ravens at Buffalo Bills")):
                with self.subTest(a=a, b=b, same=same):
                    self.check(want, dict(title=t, subtitle=a, program_id="EP1001", **same),
                               dict(title=t, subtitle=b, program_id="EP1002", **same))
            self.check(True, dict(title=t, program_id="EP1001", **same), dict(title=t, **same))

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
