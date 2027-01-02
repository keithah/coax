import unittest

from app import backups


def catalog(*streams):
    return {"groups": sorted({s[2] for s in streams}),
            "streams": [{"stream_id": sid, "name": name, "group": group, "tvg_id": tvg, "logo": ""}
                        for sid, name, group, tvg in streams]}


CATALOGS = {
    "p1": catalog(
        ("1", "US| CNN HD", "News", "CNN.us"),
        ("2", "US| FOX NEWS CHANNEL FHD", "News", "FoxNews.us"),
        ("3", "US| HBO EAST", "Movies", "HBO.us"),
        ("4", "US| HBO WEST", "Movies", "HBOWest.us"),
        ("5", "US| NBC 4 NEW YORK (WNBC)", "Locals", "WNBC.us"),
        ("6", "US| NBC 4 LOS ANGELES (KNBC)", "Locals", "KNBC.us"),
        ("7", "US| MS NOW", "News", "MSNBC.us"),
        ("8", "US| CNNI", "News", "CNNI.us"),
    ),
    "p2": catalog(
        ("a", "CNN FHD", "News", "US-CNN"),
        ("b", "FOX NEWS RAW", "News", ""),
        ("c", "HBO", "Movies", ""),
        ("d", "WNBC NBC NEW YORK", "Locals", ""),
        ("e", "MSNBC", "News", "msnbc.us"),
        ("f", "Discovery Channel", "Docs", ""),
    ),
}


def channel(name, *refs, **extra):
    ch = {"id": 1, "name": name, "streams": [{"provider": p, "stream_id": s} for p, s in refs]}
    ch.update(extra)
    return ch


def keys(results):
    return [(r["provider"], r["stream_id"]) for r in results]


class FeedTests(unittest.TestCase):
    def test_legacy_entry_still_checks_variants(self):
        streams = {sid: dict(stream_id=sid, name="News", feed=dict(language=sid))
                   for sid in ("en", "es")}
        candidate = backups.review_candidate({"by_id": streams}, "p", "en", list)
        self.assertEqual(len(candidate["_variants"]), 2)

    def test_removed_provider_is_skipped_for_primary_and_backups(self):
        index = backups.Candidates(CATALOGS, [{"id": "p2"}])
        self.assertNotIn(("p1", "1"), index.by_key)
        main = index.primary(channel("CNN", ("p1", "1"), ("p2", "a")))
        self.assertEqual(main["stream_id"], "a")

    def setUp(self):
        self.c = channel("Metro News", ("p", "1"))
        self.cat = catalog(("1", "Metro News HD", "News", "news.en"),
                           ("2", "Metro News FHD", "News", "news.es"))
        self.a, self.b = self.cat["streams"]

    def test_conflict_even_for_same_station(self):
        self.c["guide"] = {"station_id": "5"}
        self.b["station_id"] = "5"
        for left, right, reason in [
                (dict(language="English", shift="0"), dict(language="spa", shift="+1"), "Different language"),
                (dict(language="en,es", shift="0"), dict(language="es", shift="+1"), "Different time shift"),
                (dict(region="West"), dict(alias="Metro News (East)"), "Different region"),
                (dict(country="USA"), dict(country="Canada"), "Different country"),
                (dict(alias="Metro News English"), dict(alias="Metro News Spanish"), "Different language")]:
            self.a["feed"], self.b["feed"] = left, right
            result, = backups.suggest(self.c, {"p": self.cat})
            self.assertEqual((result["sure"], result["reason"]), (False, reason))
            self.assertLessEqual(result["score"], .6)

    def test_explicit_alias_before_quality(self):
        self.a["feed"] = dict(language="en")
        for alias in ("Metro News (Spanish) HD", "Metro News (ES) FHD", "Metro News [ES] HD 60FPS"):
            self.b["feed"] = dict(alias=alias)
            self.assertEqual(backups.suggest(self.c, {"p": self.cat})[0]["reason"], "Different language")
        self.b["feed"] = dict(alias="Metro News IT HD")
        self.assertTrue(backups.suggest(self.c, {"p": self.cat})[0]["sure"])

    def test_region_in_channel_name_is_not_an_alias_marker(self):
        self.c["name"] = self.a["name"] = self.b["name"] = "Comedy Central"
        self.b["feed"] = dict(region="East")
        for alias in ("Comedy Central", "Comedy Central HD"):
            self.a["feed"] = dict(alias=alias)
            self.assertTrue(backups.suggest(self.c, {"p": self.cat})[0]["sure"])
        for alias in ("Comedy Central (Central) HD", "Comedy Central West FHD"):
            self.a["feed"] = dict(alias=alias)
            self.assertEqual(backups.suggest(self.c, {"p": self.cat})[0]["reason"], "Different region")

    def test_lineup_keeps_verified_station_or_call_over_name_across_ids(self):
        self.a["feed"], self.b["feed"] = dict(language="English"), dict(language="Spanish")
        catalogs = {"p": {"streams": [self.a]}, "q": {"streams": [self.b]}}
        station = dict(name="Metro News", number=3, ids=[("4", ""), ("5", "WNBC")])
        self.b["station_id"] = "5"
        for ids in (station["ids"], station["ids"][::-1]):
            result, = backups.for_lineup([dict(station, ids=ids)], catalogs)
            self.assertEqual((result["station_id"], keys(result["sure"])), ("5", [("q", "2")]))
            self.assertEqual(result["sure"][0]["reason"], backups.STATION_WHY)
        self.a["station_id"] = "4"
        result, = backups.for_lineup([station], catalogs)
        self.assertEqual(result["sure"], [])

        station["name"] = self.b["name"] = "WNBC"
        self.a.pop("station_id")
        self.b.pop("station_id")
        result, = backups.for_lineup([station], catalogs)
        self.assertEqual(result["sure"][0]["reason"], "same call sign WNBC")

    def test_lineup_resolves_across_providers_before_filling_slots(self):
        self.a["feed"], self.b["feed"] = dict(language="English"), dict(language="Spanish")
        stations = [dict(name="Metro News", number=3, ids=[("5", "")])]
        catalogs = {"p": {"streams": [self.a]}, "q": {"streams": [self.b]}}
        result, = backups.for_lineup(stations, catalogs)
        self.assertEqual(result["sure"], [])
        self.assertEqual([r["reason"] for r in result["doubt"]], ["Multiple feed variants"] * 2)
        self.b["station_id"] = "5"
        result, = backups.for_lineup(stations, catalogs)
        self.assertEqual(keys(result["sure"]), [("q", "2")])
        self.a["station_id"] = "5"
        result, = backups.for_lineup(stations, catalogs)
        self.assertEqual(result["sure"], [])
        self.a["feed"] = dict(language="es")
        result, = backups.for_lineup(stations, catalogs)
        self.assertEqual(len(result["sure"]), 2)

    def test_unknown_tokens_do_not_hide_known_feed_conflicts(self):
        for field, mixed, other, reason in (
                ("language", "English, Klingon", "Spanish", "Different language"),
                ("country", "US, PR", "Canada", "Different country")):
            for left, right in ((mixed, other), (other, mixed)):
                with self.subTest(field=field, left=left, right=right):
                    self.a["feed"], self.b["feed"] = {field: left}, {field: right}
                    result, = backups.suggest(self.c, {"p": self.cat})
                    self.assertEqual((result["sure"], result["reason"]), (False, reason))

    def test_mixed_labels_preserve_same_name_feed_variants(self):
        self.a["feed"] = dict(language="English, Klingon")
        station = dict(name="Metro News", number=3, ids=[("5", "")])
        separate = {"p": {"streams": [self.a]}, "q": {"streams": [self.b]}}
        for language, sure in (("Spanish, Klingon", False), ("eng, Klingon", True)):
            with self.subTest(language=language):
                self.b["feed"] = dict(language=language)
                matches = backups.suggest(channel("Metro News"), {"p": self.cat})
                self.assertEqual([m["sure"] for m in matches], [sure, sure])
                lineup, = backups.for_lineup([station], separate)
                self.assertEqual(len(lineup["sure"]), 2 if sure else 0)
                if not sure:
                    for results in (matches, lineup["doubt"]):
                        self.assertEqual([m["reason"] for m in results], ["Multiple feed variants"] * 2)

    def test_unknown_tokens_alone_do_not_establish_a_conflict(self):
        self.a["feed"] = dict(language="English", country="US")
        for language, country in (("Klingon", "PR"), ("Klingon / eng", "PR; USA,")):
            self.b["feed"] = dict(language=language, country=country)
            result, = backups.suggest(self.c, {"p": self.cat})
            self.assertTrue(result["sure"])

    def test_mixed_and_unknown_only_feeds_remain_compatible(self):
        mixed = dict(language="English, Klingon", country="US, PR")
        unknown = dict(language="Klingon", country="PR")
        for left, right in ((mixed, unknown), (unknown, mixed)):
            with self.subTest(primary=left):
                self.a["feed"], self.b["feed"] = left, right
                result, = backups.suggest(self.c, {"p": self.cat})
                self.assertTrue(result["sure"], result["reason"])

    def test_overlap_aliases_quality_and_legacy(self):
        for a, b in [({}, {}), (dict(language="English", country="United States", shift="+0.0", region="West"),
                              dict(language="eng, spa", country="US", shift="0", region="PACIFIC"))]:
            self.a["feed"], self.b["feed"] = a, b
            self.assertTrue(backups.suggest(self.c, {"p": self.cat})[0]["sure"])

    def test_lineup_ambiguity_and_provider_local_ids(self):
        self.a["feed"], self.b["feed"] = dict(language="English"), dict(language="Spanish")
        station = dict(name="Metro News", number=3, ids=[("5", "")])
        result, = backups.for_lineup([station], {"p": self.cat})
        self.assertEqual((result["sure"], len(result["doubt"])), ([], 2))
        guide_only = channel("Metro News", guide=dict(xmltv_id="news.en"))
        hits = backups.suggest(guide_only, {"p": self.cat})
        self.assertEqual([h["sure"] for h in hits], [True, False])
        self.c["streams"][0]["disabled"] = True
        self.c["streams"].append(dict(provider="other", stream_id="a"))
        other = catalog(("a", "Metro News", "News", "local"))
        other["streams"][0]["feed"] = dict(language="eng")
        self.assertEqual(backups.suggest(self.c, {"p": self.cat, "other": other})[0]["reason"], "Different language")

    def test_only_feed_fields_survive_metadata_change(self):
        from unittest.mock import patch
        from app.providers import m3u
        def read(lang):
            data = m3u.parse_text(f'#EXTM3U\n#EXTINF:-1 tvg-language="{lang}" private="secret" '
                                  'tvg-name="Alias" tvg-shift="0" tvg-country="US" tvg-region="East",Metro News\n'
                                  'https://example.org/live.ts')
            with patch.object(m3u, "download", return_value=data):
                return m3u.fetch_catalog({})["streams"][0]
        a, b = read("en"), read("es")
        self.assertEqual(a["stream_id"], b["stream_id"])
        self.assertEqual(b["feed"], dict(language="es", alias="Alias", country="US", region="East", shift="0"))


class HelperTests(unittest.TestCase):
    def test_clean_strips_prefix_and_folds(self):
        self.assertEqual(backups.clean("US| cnn ᴿᴬᵂ"), "CNN RAW")

    def test_describe_ignores_quality_and_reads_region(self):
        self.assertEqual(backups.describe("US| CNN FHD")["key"], backups.describe("CNN HD")["key"])
        self.assertEqual(backups.describe("HBO Pacific")["region"], "WEST")
        self.assertEqual(backups.describe("NBC (WNBC)")["code"], "WNBC")

    def test_tvg_key(self):
        self.assertEqual(backups.tvg_key("CNN.us"), "cnn")
        self.assertEqual(backups.tvg_key("US-CNN"), "cnn")
        self.assertEqual(backups.tvg_key("ab"), "")

    def test_similarity_bounds(self):
        a, b = backups.describe("Discovery Channel"), backups.describe("Discovery")
        self.assertEqual(backups.similarity(a, b), 1.0)
        self.assertEqual(backups.similarity(a, backups.describe("")), 0.0)


class SuggestTests(unittest.TestCase):
    def test_same_name_across_providers_excludes_current(self):
        out = backups.suggest(channel("CNN", ("p1", "1")), CATALOGS)
        self.assertIn(("p2", "a"), keys(out))
        self.assertNotIn(("p1", "1"), keys(out))
        self.assertNotIn(("p1", "8"), keys(out))   # CNNI is a different channel
        top = out[0]
        self.assertEqual(top["reason"], "same name")
        self.assertTrue(top["sure"])
        self.assertEqual(set(top), {"provider", "stream_id", "name", "group", "score", "reason", "sure"})
        self.assertEqual(top["group"], "News")

    def test_quality_and_filler_words_ignored(self):
        out = backups.suggest(channel("Fox News", ("p1", "2")), CATALOGS)
        self.assertEqual(keys(out), [("p2", "b")])

    def test_never_mixes_east_and_west(self):
        out = backups.suggest(channel("HBO", ("p1", "3")), CATALOGS)
        self.assertEqual(keys(r for r in out if r["sure"]), [("p2", "c")])
        west = backups.suggest(channel("HBO West", ("p1", "4")), CATALOGS)
        self.assertEqual([r for r in west if r["sure"]], [])        # the East feeds only to review, unchecked
        self.assertEqual({r["reason"] for r in west}, {backups.OTHER_COAST})
        self.assertTrue(all(r["score"] < 0.85 for r in west))

    def test_call_sign_only_matches_same_call_sign(self):
        out = backups.suggest(channel("NBC 4 New York (WNBC)", ("p1", "5")), CATALOGS)
        self.assertEqual(keys(out), [("p2", "d")])
        self.assertEqual(out[0]["reason"], "same call sign WNBC")

    def test_same_guide_id_catches_renamed_channel(self):
        out = backups.suggest(channel("MS NOW", ("p1", "7")), CATALOGS)
        self.assertEqual(keys(out), [("p2", "e")])
        self.assertEqual(out[0]["reason"], "same guide ID")

    def test_shared_dummy_guide_id_is_not_sure(self):
        # A real lineup put one dummy guide ID on CBS, NBC Sports Chicago and a local independent station.
        cats = {"p1": catalog(("1", "US: CBS 4K", "4K", "StreamingOnThisService.bossdummy")),
                "p2": catalog(("a", "IND-KUNP", "Locals", "StreamingOnThisService.bossdummy"),
                              ("b", "CBS FHD", "Locals", "StreamingOnThisService.bossdummy"))}
        out = backups.suggest(channel("CBS 4K", ("p1", "1")), cats)
        self.assertEqual([(r["stream_id"], r["reason"], r["sure"]) for r in out],
                         [("b", "same name", True), ("a", "same guide ID, different name", False)])
        self.assertLess(out[1]["score"], 0.85)  # below the Channels page's pre-check

    def test_short_names_need_the_same_start(self):
        self.assertTrue(backups.names_agree(backups.describe("MS NOW"), backups.describe("MSNBC")))
        self.assertFalse(backups.names_agree(backups.describe("FX"), backups.describe("FOX")))
        cats = {"p1": catalog(("1", "FX HD", "Ent", "fxnetworks.us")), "p2": catalog(("a", "FOX", "Ent", "fxnetworks.us"))}
        out = backups.suggest(channel("FX", ("p1", "1")), cats)
        self.assertEqual([(r["reason"], r["sure"]) for r in out], [("same guide ID, different name", False)])

    def test_fast_streams_back_up_only_by_station(self):
        cats = {"fc": catalog(("1", "NHL", "Tubi", "nhl.us")),
                "p1": catalog(("2", "US| NHL", "US| TUBI", ""), ("3", "US| NHL NETWORK HD", "US| SPORTS", ""),
                              ("4", "US| FOX NEWS CHANNEL HD", "US| NEWS", ""))}
        out = backups.suggest(channel("NHL Network", tvg_id="nhl.us"), cats)
        self.assertEqual(keys(r for r in out if r["sure"]), [("p1", "3")])   # the FAST "NHL" only to review
        self.assertEqual({r["reason"] for r in out if not r["sure"]}, {backups.FAST_COPY})
        cats["fc"]["streams"][0]["station_id"] = "58570"
        out = backups.suggest(channel("NHL Network", guide={"station_id": "58570"}), cats)
        self.assertEqual([(r["stream_id"], r["reason"]) for r in out if r["sure"]],
                         [("3", "same name"), ("1", "same Gracenote station")])
        self.assertTrue(backups.suggest(channel("Fox News"), cats)[0]["sure"])
        # group names from a real provider: FAST services, and services that also carry the real networks
        fast = ["USA | PlexTV", "USA | Plex TV", "USA | Peacock LIVE TV", "USA | SAMSUNG TV+", "Local Now"]
        paid = ["USA | Amazon Prime", "Fubo TV", "USA | Peacock Events", "USA | Entertainment"]
        self.assertEqual([g for g in fast + paid if backups.FAST.search(g)], fast)

    def test_short_name_equal_only_through_filler_is_weak(self):
        # From a dry run over 1,439 real channel names: these four were the only pairs demoted, all other channels.
        cats = {"p2": catalog(("1", "NFL Network", "Sports", ""), ("2", "US: NBA TV", "Sports", ""),
                              ("3", "Gusto TV", "Food", ""), ("4", "US: Fox Business", "News", ""))}
        for name, sid in [("NFL Channel", "1"), ("The NBA Channel", "2"), ("NHL", None)]:
            out = [r for r in backups.suggest(channel(name), cats) if r["stream_id"] == sid]
            self.assertEqual([(r["reason"], r["sure"], r["score"] < 0.85) for r in out],
                             [("same name apart from Channel, Network or TV", False, True)] if sid else [], name)
        cats["p2"]["streams"] += [{"stream_id": "5", "name": "Golf Channel", "group": "Sports", "tvg_id": ""},
                                  {"stream_id": "6", "name": "US: CW", "group": "Ent", "tvg_id": ""}]
        for name, sid in [("Gusto", "3"), ("FOX Business Network", "4"), ("The Golf Channel", "5"), ("The CW", "6")]:
            self.assertEqual([(r["stream_id"], r["reason"]) for r in backups.suggest(channel(name), cats)][:1],
                             [(sid, "same name")], name)
        # a bare short name is the same channel (from review: these had lost their sure backups)
        for name, other in [("USA Network", "US: USA"), ("USA Network", "USA HD"), ("TBS", "TBS Network"),
                            ("AMC", "AMC TV"), ("TLC", "TLC Channel"), ("Food Network", "Food")]:
            out = backups.suggest(channel(name), {"p3": catalog(("9", other, "Ent", ""))})
            self.assertEqual([(r["reason"], r["sure"]) for r in out], [("same name", True)], (name, other))

    def test_similar_name_is_weaker(self):
        out = backups.suggest(channel("Discovery Channel HD"), CATALOGS)
        self.assertEqual(keys(out), [("p2", "f")])
        self.assertEqual(out[0]["reason"], "same name")
        out = backups.suggest(channel("Discovry"), CATALOGS)
        self.assertEqual(keys(out), [("p2", "f")])
        self.assertTrue(out[0]["reason"].startswith("similar name"))
        self.assertFalse(out[0]["sure"])
        self.assertLess(out[0]["score"], backups.SCORE_SAME_TVG)

    def test_scores_sorted_in_range_and_capped(self):
        many = {"p": catalog(*[(str(i), "ESPN %s" % q, "Sports", "")
                               for i, q in enumerate(["HD", "FHD", "SD", "RAW", "4K", "", "HEVC"] * 3)])}
        out = backups.suggest(channel("ESPN"), many)
        self.assertEqual(len(out), backups.MAX_SUGGESTIONS)
        scores = [r["score"] for r in out]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertTrue(all(0.0 <= s <= 1.0 for s in scores))
        self.assertIn("FHD", out[0]["name"])   # best quality first

    def test_empty_inputs(self):
        self.assertEqual(backups.suggest(channel("CNN"), {}), [])
        self.assertEqual(backups.suggest({"name": "", "streams": []}, CATALOGS), [])
        self.assertEqual(backups.suggest(channel("CNN"), {"p": {"groups": [], "streams": None}}), [])


# An HDHomeRun tuner's /lineup.json rows as app.providers.hdhomerun lists them (name = GuideName, id = GuideNumber).
HDHR = {"hd": catalog(
    ("7.1", "WABC-DT", "HDHomeRun", ""), ("7.2", "LAFF", "HDHomeRun", ""), ("7.3", "ION", "HDHomeRun", ""),
    ("5.1", "KTLA-HD", "HDHomeRun", ""), ("5.2", "KTLA-D2", "HDHomeRun", ""), ("4.1", "WNBC", "HDHomeRun", ""),
    ("2.1", "KCBS-TV", "HDHomeRun", ""), ("2.2", "WCBS-DT2", "HDHomeRun", ""), ("11.1", "FOX 11", "HDHomeRun", ""),
    ("11.2", "Grit", "HDHomeRun", ""), ("11.3", "COZI", "HDHomeRun", ""), ("11.4", "Bounce", "HDHomeRun", ""),
    ("13.1", "13.1", "HDHomeRun", ""))}


class TunerCallSignTests(unittest.TestCase):
    def found(self, name, call_sign=""):
        guide = {"mode": "gracenote", "station_id": "1", "call_sign": call_sign} if call_sign else {}
        return keys(backups.suggest(channel(name, guide=guide), HDHR))

    def test_station_call_sign_pairs_the_tuner_row(self):
        self.assertEqual(self.found("ABC", "WABC"), [("hd", "7.1")])
        self.assertEqual(self.found("KTLA 5", "KTLADT"), [("hd", "5.1")])      # "-HD" read like "-DT"
        self.assertEqual(self.found("NBC 4 New York", "WNBC"), [("hd", "4.1")])
        self.assertEqual(self.found("CBS 2", "KCBS"), [("hd", "2.1")])

    def test_call_sign_in_the_channel_name_pairs(self):
        self.assertEqual(self.found("WABC"), [("hd", "7.1")])
        self.assertEqual(self.found("ABC 7 (WABC)"), [("hd", "7.1")])

    def test_no_subchannel_and_no_other_market(self):
        self.assertEqual(self.found("ABC", "KABC"), [])                        # WABC is New York, KABC Los Angeles
        self.assertEqual(self.found("CBS 2", "WCBS"), [])                      # WCBS-DT2 is its subchannel
        self.assertEqual(self.found("KTLA", "KTLA"), [("hd", "5.1")])          # not KTLA-D2
        self.assertEqual(self.found("KTLA 5 (KTLA)"), [("hd", "5.1")])
        self.assertEqual(self.found("CBS 2 (WCBS)"), [])

    def test_quality_suffix_still_pairs_by_the_call_sign_in_the_name(self):
        """Only a numbered subchannel ("-D2", "-DT2") is another channel; "-FHD", "_HD", "(HD)", "-4K" are the
        station itself, as before the subchannel guard."""
        cat = {"x": catalog(*[(n, n, "Locals", "") for n in
                              ("KTLA-FHD", "KTLA_HD", "KTLA(HD)", "KTLA-4K", "KTLA-UHD", "KTLA-D2", "KTLA-DT3")])}
        got = keys(backups.suggest(channel("CW (KTLA)"), cat))
        self.assertEqual(sorted(sid for _, sid in got), ["KTLA(HD)", "KTLA-4K", "KTLA-FHD", "KTLA-UHD", "KTLA_HD"])

    def test_subchannel_network_pairs_by_name(self):
        self.assertEqual(self.found("LAFF"), [("hd", "7.2")])
        self.assertEqual(self.found("Bounce TV"), [("hd", "11.4")])

    def test_a_tuner_channel_finds_the_call_sign_inside_an_iptv_name(self):
        cat = dict(HDHR, ip=catalog(("1", "US| ABC 7 NEW YORK (WABC)", "Locals", ""),
                                    ("2", "US| ABC 7 LOS ANGELES (KABC)", "Locals", ""),
                                    ("3", "US| CBS 2 NEW YORK (WCBS)", "Locals", "")))
        sure = lambda name, ref: [(r["provider"], r["stream_id"]) for r in backups.suggest(channel(name, ref), cat)
                                  if r["sure"]]
        self.assertEqual(sure("WABC-DT", ("hd", "7.1")), [("ip", "1")])        # never KABC
        self.assertEqual(sure("WCBS-DT2", ("hd", "2.2")), [])                  # the subchannel, never WCBS


class HandKeptLineupTests(unittest.TestCase):
    """Rules read from a lineup kept by hand (Dec 16, 2026)."""

    def test_names_as_panels_write_them(self):
        cats = {"p2": catalog(("1", "USA  NFL RED ZONE", "United States", ""), ("2", "US Cooking Channel (S)", "US", ""),
                              ("3", "ESPNews HD", "Sports", ""), ("4", "SundanceTV HD", "Movies", ""),
                              ("5", "Crime + Investigation HD", "Docs", ""), ("6", "Network", "Docs", ""))}
        for name, sid in (("NFL Redzone", "1"), ("Cooking Channel", "2"), ("ESPN News", "3"), ("Sundance TV", "4"),
                          ("Crime & Investigation Network", "5")):
            self.assertEqual([r["stream_id"] for r in backups.suggest(channel(name), cats) if r["sure"]], [sid], name)
        self.assertEqual(backups.suggest(channel("USA Network"), cats), [])    # "USA " with one space is the name
        self.assertNotEqual(backups.describe("AMC+")["key"], backups.describe("AMC")["key"])

    def test_lowercase_source_tag_is_stripped(self):
        cats = {"p2": catalog(("1", "US Cooking Channel (s)", "US", ""), ("2", "HBO (w)", "US", ""))}
        self.assertEqual([r["stream_id"] for r in backups.suggest(channel("Cooking Channel"), cats) if r["sure"]], ["1"])
        self.assertEqual(backups.clean("HBO (w)"), "HBO (W)")   # a coast mark stays

    def test_no_new_sure_match_between_different_feeds(self):
        """Review of the rules above: numbers are never squeezed, (E)/(W)/(P) keep their coast, a glued TV keeps
        filler_only."""
        def sure(name, stream):
            return [r for r in backups.suggest(channel(name), {"p": catalog(("1", stream, "g", ""))}) if r["sure"]]
        for name, stream in (("Fox Sports 1", "Fox Sports 11"), ("Showtime 2", "Showtime 22"), ("HBO", "US: HBO (W)"),
                             ("Starz", "Starz (P)"), ("NBA Channel", "NBATV"), ("NFL Channel", "NFLNETWORK")):
            self.assertEqual(sure(name, stream), [], (name, stream))
        self.assertTrue(sure("NBA TV", "NBATV"))

    def test_iptv_only_fills_the_gap_to_two_feeds(self):
        providers = [{"id": "fc", "type": "fastchannels"}, {"id": "tps", "type": "xtream"}, {"id": "pia", "type": "xtream"}]
        cats = {"fc": catalog(("1", "ESPN", "ESPN", "")),
                "tps": catalog(("2", "US: ESPN FHD", "USA | Sports", ""), ("3", "US: ESPN", "USA | Sports", "")),
                "pia": catalog(("4", "US: ESPN", "US Sports", ""))}
        found = backups.suggest(channel("ESPN"), cats)
        self.assertEqual(keys(backups.fill_iptv(found, providers, "ESPN")), [("fc", "1"), ("tps", "3")])  # the plain copy
        self.assertEqual(keys(backups.fill_iptv(found, providers, "ESPN", have=["fc"])), [("fc", "1")])
        self.assertEqual(keys(backups.fill_iptv(found, providers, "ESPN", have=["fc", "tps"])), [("fc", "1")])
        no_fc = [r for r in found if r["provider"] != "fc"]
        self.assertEqual(keys(backups.fill_iptv(no_fc, providers, "ESPN")), [("tps", "3"), ("pia", "4")])
        # an existing IPTV provider counts: do not add a second from it while another provider is free
        self.assertEqual(keys(backups.fill_iptv(no_fc, providers, "ESPN", have=["tps"])), [("pia", "4")])


class GroupOrderTests(unittest.TestCase):
    # A FastChannels provider: "ESPN" is the network's own service, the other two are TV services.
    FC = {"id": "fc", "type": "fastchannels", "groups": ["DirecTV", "Fubo TV", "ESPN"]}
    CATALOG = {"streams": (
        [{"stream_id": "f-acc", "name": "ACC Network", "group": "Fubo TV"},
         {"stream_id": "d-acc", "name": "ACC Network", "group": "DirecTV"},
         {"stream_id": "f-cat", "name": "Cat Courtroom", "group": "Fubo TV"},
         {"stream_id": "d-cat", "name": "Cat Courtroom", "group": "DirecTV"},
         {"stream_id": "e-acc", "name": "ACC Network", "group": "ESPN"},
         {"stream_id": "e-espn", "name": "ESPN", "group": "ESPN"}]
        + [{"stream_id": "f%d" % i, "name": "Filler %d" % i, "group": "Fubo TV"} for i in range(5)]
        + [{"stream_id": "d%d" % i, "name": "Filler %d" % i, "group": "DirecTV"} for i in range(3)])}

    def order(self, *refs):
        groups = backups.fc_groups([self.FC, {"id": "ip", "type": "xtream", "groups": ["News"]}], {"fc": self.CATALOG})
        refs = [{"provider": p, "stream_id": s} for p, s in refs]
        return keys(backups.own_group_first(refs, lambda r: groups.get((r["provider"], r["stream_id"]))))

    def test_own_group_then_the_users_order(self):
        # ESPN is last in the user's order and still first: it is the smallest group with the channel.
        self.assertEqual(self.order(("fc", "f-acc"), ("fc", "e-acc"), ("fc", "d-acc")),
                         [("fc", "e-acc"), ("fc", "d-acc"), ("fc", "f-acc")])

    def test_other_providers_keep_their_places(self):
        self.assertEqual(self.order(("ip", "1"), ("fc", "f-acc"), ("ip", "2"), ("fc", "e-acc")),
                         [("ip", "1"), ("fc", "e-acc"), ("ip", "2"), ("fc", "f-acc")])
        self.assertEqual(self.order(("ip", "1"), ("ip", "2")), [("ip", "1"), ("ip", "2")])

    def test_every_stream_of_the_own_group_goes_first(self):
        # ESPN has the channel twice: both go ahead of DirecTV, which is first in the user's order.
        self.assertEqual(self.order(("fc", "d-acc"), ("fc", "e-acc"), ("fc", "f-acc"), ("fc", "e-espn")),
                         [("fc", "e-acc"), ("fc", "e-espn"), ("fc", "d-acc"), ("fc", "f-acc")])

    def test_a_stream_fastchannels_cannot_play_is_never_moved(self):
        catalog = {"streams": [dict(s, fc_state="DRM") if s["stream_id"] == "e-acc" else s
                               for s in self.CATALOG["streams"]]}
        groups = backups.fc_groups([self.FC], {"fc": catalog})
        self.assertNotIn(("fc", "e-acc"), groups)
        self.assertEqual(groups[("fc", "e-espn")][1], 2)      # it still counts in its group's size
        refs = [{"provider": "fc", "stream_id": s} for s in ("f-acc", "e-acc", "d-acc")]
        self.assertEqual(keys(backups.own_group_first(refs, lambda r: groups.get((r["provider"], r["stream_id"])))),
                         [("fc", "d-acc"), ("fc", "e-acc"), ("fc", "f-acc")])

    def test_groups_of_one_size_follow_the_users_order(self):
        fc = dict(self.FC, groups=["Fubo TV", "DirecTV"])
        catalog = {"streams": [s for s in self.CATALOG["streams"] if s["stream_id"] in ("f-cat", "d-cat")]}
        groups = backups.fc_groups([fc], {"fc": catalog})
        refs = [{"provider": "fc", "stream_id": s} for s in ("d-cat", "f-cat")]
        self.assertEqual(keys(backups.own_group_first(refs, lambda r: groups.get((r["provider"], r["stream_id"])))),
                         [("fc", "f-cat"), ("fc", "d-cat")])

    def test_for_lineup_puts_the_own_group_first(self):
        station = {"number": "70", "name": "ACC Network", "ids": [("111", "")]}
        catalogs = {"fc": self.CATALOG}
        plain = backups.for_lineup([station], catalogs, first=["fc"])
        self.assertEqual(plain[0]["sure"][0]["stream_id"], "f-acc")     # without the groups: the catalog's order
        found = backups.for_lineup([station], catalogs, first=["fc"], groups=backups.fc_groups([self.FC], catalogs))
        self.assertEqual([s["stream_id"] for s in found[0]["sure"]], ["e-acc", "d-acc", "f-acc"])

    def test_a_doubtful_match_in_a_small_group_is_not_the_own_group(self):
        # "ACC Network Extra" alone in a one-stream group: no sure match, so it never leads the sure ones.
        catalog = {"streams": [{"stream_id": "x-acc", "name": "ACC Network Extra", "group": "Tiny"}]
                   + self.CATALOG["streams"]}
        fc = dict(self.FC, groups=["Tiny"] + self.FC["groups"])
        station = {"number": "70", "name": "ACC Network", "ids": [("111", "")]}
        found = backups.for_lineup([station], {"fc": catalog}, first=["fc"],
                                   groups=backups.fc_groups([fc], {"fc": catalog}))
        self.assertEqual([s["stream_id"] for s in found[0]["sure"]], ["e-acc", "d-acc", "f-acc"])
        self.assertNotIn("x-acc", [s["stream_id"] for s in found[0]["sure"]])


if __name__ == "__main__":
    unittest.main()
