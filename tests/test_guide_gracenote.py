"""Tests for app.guide.gracenote using a fake Channels DVR (no network)."""

import json
import os
import tempfile
import unittest
import urllib.parse
from unittest import mock

from app import guide
from app.guide import gracenote

FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "guide")


class FakeChannelsDvr:
    """Answers the three Channels DVR endpoints from tests/fixtures/guide/cdvr.json."""

    def __init__(self):
        with open(os.path.join(FIXTURES, "cdvr.json"), encoding="utf-8") as f:
            self.data = json.load(f)
        self.urls = []

    def __call__(self, url, timeout=None):
        self.urls.append(url)
        path = urllib.parse.urlsplit(url).path
        if path.startswith("/tms/stations/"):
            term = urllib.parse.unquote(path[len("/tms/stations/"):]).strip('"')
            return self.data["search"].get(term, [])
        if path.startswith("/tms/lineups/USA/"):
            return self.data["lineups"]
        if path.startswith("/tms/lineups/"):
            raise gracenote.GracenoteError("HTTP 400 from Channels DVR: invalid_lineup 1005")
        if path.startswith("/dvr/guide/stations/"):
            lineup = urllib.parse.unquote(path[len("/dvr/guide/stations/"):])
            return self.data["stations"].get(lineup, [])
        raise gracenote.GracenoteError("HTTP 404")


CDVR = "http://cdvr.test:8089"


class GracenoteTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(guide, "CACHE_DIR", self.tmp.name)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.fake = FakeChannelsDvr()
        patcher = mock.patch.object(gracenote, "_get_json", self.fake)
        patcher.start()
        self.addCleanup(patcher.stop)

    def index(self):
        return gracenote.lineup_index(CDVR, [("USA", "10001")])


class SearchTests(GracenoteTestBase):
    def test_search_plain_then_quoted_and_normalizes(self):
        results = gracenote.search(CDVR + "/", "CNN")
        self.assertEqual(self.fake.urls, [CDVR + "/tms/stations/CNN", CDVR + "/tms/stations/%22CNN%22"])
        self.assertEqual(results[0]["station_id"], "10142")
        self.assertEqual(results[0]["name"], "Cable News Network")
        self.assertEqual(results[0]["logo"], "https://example.invalid/cnn.png")
        self.assertTrue(results[0]["outside"])

    def test_search_cleans_ampersand_and_non_ascii(self):
        gracenote.search(CDVR, "  A&E  Caf\u00e9 ")
        self.assertIn(CDVR + "/tms/stations/%22A%20and%20E%20Cafe%22", self.fake.urls)

    def test_empty_query_does_no_request(self):
        self.assertEqual(gracenote.search(CDVR, "  \u4e2d\u6587 "), [])
        self.assertEqual(self.fake.urls, [])

    def test_non_list_response_is_empty(self):
        with mock.patch.object(gracenote, "_get_json", return_value={"error": "x"}):
            self.assertEqual(gracenote.search(CDVR, "CNN"), [])


class IndexTests(GracenoteTestBase):
    def test_index_fills_names_by_call_sign_and_records_lineups(self):
        index = self.index()
        stations = index["stations"]
        self.assertEqual(stations["10142"]["name"], "Cable News Network")
        self.assertEqual(stations["10003"]["lineups"],
                         ["Spectrum New York", "Local Over the Air Broadcast 10001"])
        self.assertEqual(stations["10003"]["countries"], ["USA"])
        self.assertEqual(index["problems"], [])

    def test_index_is_cached(self):
        self.index()
        count = len(self.fake.urls)
        self.index()
        self.assertEqual(len(self.fake.urls), count)
        self.assertTrue(any(n == "gracenote-index-USA10001.json"
                            for n in os.listdir(self.tmp.name)))

    def test_bad_country_is_reported_not_fatal(self):
        index = gracenote.lineup_index(CDVR, [("USA", "10001"), ("GBR", "XX")])
        self.assertIn("10142", index["stations"])
        self.assertEqual(len(index["problems"]), 1)
        self.assertIn("postal code", index["problems"][0])

    def test_all_countries_failing_raises(self):
        with self.assertRaises(gracenote.GracenoteError):
            gracenote.lineup_index(CDVR, [("GBR", "XX")])


class NormalizationTests(unittest.TestCase):
    def test_tokens_drop_feed_words_and_prefixes(self):
        self.assertEqual(gracenote.tokens("US| Comedy Central HD"), frozenset({"comedy", "central"}))
        self.assertEqual(gracenote.tokens("[UK] The History Channel East"), frozenset({"history"}))
        self.assertEqual(gracenote.tokens("HBO West"), frozenset({"hbo", "pacific"}))
        self.assertEqual(gracenote.tokens("C-SPAN 2"), frozenset({"cspan2"}))
        self.assertEqual(gracenote.tokens("Nat Geo"), frozenset({"national", "geographic"}))
        self.assertEqual(gracenote.tokens("A&E"), frozenset({"a", "and", "e"}))

    def test_explicit_callsign(self):
        self.assertEqual(gracenote.explicit_callsign("ABC 7 New York (WABC)"), "WABC")
        self.assertEqual(gracenote.explicit_callsign("KTLA-DT Los Angeles"), "KTLA")
        self.assertEqual(gracenote.explicit_callsign("US| WNYC"), "WNYC")
        self.assertIsNone(gracenote.explicit_callsign("CNN"))
        self.assertIsNone(gracenote.explicit_callsign("Weather Channel"))

    def test_search_phrase(self):
        self.assertEqual(gracenote.search_phrase("US| ESPN HD (backup)"), "ESPN")

    def test_hd_preference(self):
        self.assertTrue(gracenote.wants_hd("CNN FHD"))
        self.assertFalse(gracenote.wants_hd("CNN"))


class SuggestTests(GracenoteTestBase):
    def test_explicit_callsign_is_matched(self):
        result = gracenote.suggest("ABC 7 (WABC)", CDVR, index=self.index())
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["best"]["station_id"], "10003")
        self.assertEqual(result["best"]["confidence"], 1.0)
        self.assertIn("call sign WABC", result["best"]["reason"])

    def test_acronym_call_sign_matches(self):
        result = gracenote.suggest("US| CNN", CDVR, index=self.index())
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["best"]["station_id"], "10142")
        self.assertEqual(result["best"]["name"], "Cable News Network")

    def test_hd_channel_picks_hd_station(self):
        sd = gracenote.suggest("ESPN", CDVR, index=self.index())
        hd = gracenote.suggest("US| ESPN FHD", CDVR, index=self.index())
        self.assertEqual(sd["best"]["station_id"], "10179")
        self.assertEqual(hd["best"]["station_id"], "32645")

    def test_hd_station_name_is_not_an_acronym_match(self):
        # "Cable News Network HD" has initials CNNH, so CNNHD is not taken as the
        # name "CNN"; like the reference scripts, the SD acronym match wins.
        result = gracenote.suggest("CNN HD", CDVR, index=self.index())
        self.assertEqual(result["best"]["station_id"], "10142")

    def test_exact_name_with_east_suffix(self):
        result = gracenote.suggest("Comedy Central East", CDVR, index=self.index())
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["best"]["station_id"], "10149")

    def test_west_feed_maps_to_pacific(self):
        result = gracenote.suggest("Comedy Central West", CDVR, index=self.index())
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["best"]["station_id"], "62420")

    def test_call_sign_that_is_not_the_name_goes_to_review(self):
        result = gracenote.suggest("Retro", CDVR, index=self.index())
        self.assertEqual(result["status"], "review")
        self.assertIsNone(result["best"])
        self.assertEqual(result["candidates"][0]["station_id"], "84317")

    def test_outside_lineups_never_matched(self):
        result = gracenote.suggest("UK: Sky Sports Main Event", CDVR, index=self.index())
        self.assertEqual(result["status"], "review")
        self.assertIsNone(result["best"])
        ids = [c["station_id"] for c in result["candidates"]]
        self.assertEqual(ids[0], "77001")
        self.assertNotIn("77999", ids)   # test feed filtered
        self.assertNotIn("77998", ids)   # VOD provider filtered
        self.assertTrue(result["candidates"][0]["outside"])
        self.assertIn("outside your lineups", result["candidates"][0]["reason"])

    def test_without_index_only_review(self):
        result = gracenote.suggest("CNN", CDVR)
        self.assertEqual(result["status"], "review")
        self.assertEqual(result["candidates"][0]["station_id"], "10142")

    def test_countries_argument_builds_index(self):
        result = gracenote.suggest("ESPN HD", CDVR, countries=[("USA", "10001")])
        self.assertEqual(result["status"], "matched")
        self.assertEqual(result["best"]["station_id"], "32645")

    def test_nothing_found(self):
        result = gracenote.suggest("Zzqx Qwerty", CDVR, index=self.index())
        self.assertEqual(result["status"], "unmatched")
        self.assertEqual(result["candidates"], [])

    def test_candidates_have_confidence_and_reason(self):
        result = gracenote.suggest("ESPN", CDVR, index=self.index())
        for cand in result["candidates"]:
            self.assertGreaterEqual(cand["confidence"], 0)
            self.assertLessEqual(cand["confidence"], 1)
            self.assertTrue(cand["reason"])
        scores = [c["confidence"] for c in result["candidates"]]
        self.assertEqual(scores[0], max(scores))


class BulkSuggestTests(GracenoteTestBase):
    def test_the_station_whose_call_sign_is_the_name_leads_its_regional_feeds(self):
        # Gracenote's real answer for "ESPN 2": regional feeds share the name; the US one is "ESPN2", call sign ESPN2.
        rows = [("37747", "ESPN2MX", "ESPN 2", ["es"]), ("10180", "ESP2ME", "ESPN 2", ["en"]),
                ("63212", "ESP2LN", "ESPN 2", ["en"]), ("12444", "ESPN2", "ESPN2", ["en"]),
                ("103359", "ESPN2AZ", "ESPN2", ["en-AU"])]
        fake = lambda url, q: [gracenote._station({"stationId": a, "callSign": b, "name": c, "bcastLangs": d}, outside=True)
                               for a, b, c, d in rows]
        for name in ("ESPN 2", "US: ESPN 2 HD"):
            out = gracenote.suggest(name, cdvr_url="http://x", index={}, search_fn=fake)
            self.assertEqual(out["candidates"][0]["station_id"], "12444", name)
            self.assertEqual(out["status"], "review")                       # outside your lineups: never a sure match
            self.assertIn("share this name", out["candidates"][0]["doubt"])
            self.assertIn("Auto-match region", out["candidates"][0]["doubt"])   # no region set: say how to fix it
            regional = next(c for c in out["candidates"] if c["station_id"] == "10180")
            self.assertEqual(regional["confidence"], 0.6)                    # a same-named regional feed: a guess

    def test_a_saved_station_outside_your_lineups_is_doubted_only_with_a_surer_one(self):
        st = lambda sid, name, call: dict(gracenote._station({"stationId": sid, "callSign": call, "name": name}), lineups=["X"])
        m = gracenote.Matcher([st("12444", "ESPN2", "ESPN2"), st("1", "News A", "NWSA"), st("2", "News A", "NWSB")])
        self.assertIn("ESPN2 (ESPN2, 12444)", gracenote.saved_doubt(m, "ESPN 2", "10180"))
        self.assertEqual(gracenote.saved_doubt(m, "ESPN 2", "12444"), "")          # in your lineups
        self.assertEqual(gracenote.saved_doubt(m, "ESPN8 The Ocho", "161567"), "")  # outside, nothing surer
        self.assertEqual(gracenote.saved_doubt(m, "News A", "999"), "")            # two share the name: no claim
        m.match = None                                                             # asked again: no second search
        self.assertIn("ESPN2 (ESPN2, 12444)", gracenote.saved_doubt(m, "ESPN 2", "10180"))

    def test_a_lone_station_outside_your_lineups_is_not_doubted_unless_foreign(self):
        fake = lambda langs: lambda url, q: [gracenote._station(
            {"stationId": "7", "callSign": "BRVVLT", "name": "Bravo Vault", "bcastLangs": langs}, outside=True)]
        doubt = lambda langs: gracenote.suggest("Bravo Vault", cdvr_url="http://x", index={"stations": {"1": dict(
            gracenote._station({"stationId": "1", "callSign": "ZZZ", "name": "Zzz"}), lineups=["X"])}},
            search_fn=fake(langs))["candidates"][0]["doubt"]
        self.assertEqual(doubt(["en"]), "")
        self.assertIn("UK feed", doubt(["en-GB"]))

    def test_a_network_in_parentheses_is_not_a_call_sign(self):
        # "KHSL (CBS) News 12 Redding CA" was a sure match for CBS Sports Network: "(CBS)" read as a call sign, and
        # CBSSN was the only call sign starting with it.
        st = lambda sid, name, call: dict(gracenote._station({"stationId": sid, "callSign": call, "name": name}), lineups=["X"])
        m = gracenote.Matcher([st("16365", "CBS Sports Network", "CBSSN"), st("1", "", "KPIXDT"), st("2", "", "KPIXD2")])
        self.assertIsNone(gracenote.explicit_callsign("KHSL (CBS) News 12 Redding CA"))
        self.assertEqual(gracenote.explicit_callsign("CTV Toronto (CFTO)"), "CFTO")
        self.assertEqual(gracenote.explicit_callsign("CTV Winnipeg CKY-DT"), "CKY")
        status, best, _, _ = m.match("KHSL (CBS) News 12 Redding CA")
        self.assertNotEqual(status, gracenote.MATCHED)
        status, best, cands, _ = m.match("CBS 5 (KPIX)")                 # the station's own feeds still found
        self.assertEqual({c["call_sign"] for c in cands}, {"KPIXDT", "KPIXD2"})
        m = gracenote.Matcher([st("3", "", "KILALD"), st("4", "", "WWDGCD2"), st("5", "", "WGNTV"), st("6", "", "WGNX")])
        for name, call in (("Estrella (KILA)", "KILALD"), ("Me TV (WWDG)", "WWDGCD2"), ("WGN 9 (WGN)", "WGNTV")):
            self.assertEqual([c["call_sign"] for c in m.match(name)[2]], [call])   # low power and class A feeds too

    def test_bulk_keeps_order_and_ids(self):
        channels = [{"id": 1, "name": "CNN"}, {"id": 2, "name": "ESPN HD"},
                    {"id": 3, "name": "Zzqx"}]
        results = gracenote.bulk_suggest(channels, CDVR, index=self.index())
        self.assertEqual([r["channel_id"] for r in results], [1, 2, 3])
        self.assertEqual(results[0]["best"]["station_id"], "10142")
        self.assertEqual(results[1]["best"]["station_id"], "32645")
        self.assertEqual(results[2]["status"], "unmatched")

    def test_bulk_survives_unreachable_server(self):
        index = self.index()

        def down(url, timeout=None):
            raise gracenote.GracenoteUnreachable("down")

        with mock.patch.object(gracenote, "_get_json", down):
            results = gracenote.bulk_suggest(
                [{"id": 1, "name": "Sky Sports Main Event"}, {"id": 2, "name": "CNN"}],
                CDVR, index=index)
        self.assertEqual(results[0]["status"], "unmatched")
        self.assertEqual(results[1]["status"], "matched")


if __name__ == "__main__":
    unittest.main()


class LookupFixTests(unittest.TestCase):
    """Failures seen on a real server: foreign feeds ranked like US ones, brand-less look-alikes, run-together names."""

    def st(self, sid, name, call, langs=("en",), outside=True):
        return {"station_id": sid, "call_sign": call, "name": name, "type": "Satellite", "affiliate": "", "logo": "",
                "langs": list(langs), "lineups": [], "countries": [], "outside": outside}

    def test_language_weight(self):
        self.assertEqual(gracenote.language_weight(self.st("1", "x", "X", ["en"])), 1.0)
        self.assertEqual(gracenote.language_weight(self.st("1", "x", "X", [])), 1.0)
        self.assertLess(gracenote.language_weight(self.st("1", "x", "X", ["en-GB"])), 1.0)
        self.assertLess(gracenote.language_weight(self.st("1", "x", "X", ["es"])),
                        gracenote.language_weight(self.st("1", "x", "X", ["en-GB"])))

    def test_us_feed_ranks_above_uk_feed_of_same_name(self):
        uk = self.st("109252", "Love Nature", "LONAVM", ["en-GB"])
        us = self.st("52745", "Love Nature", "NATUR", ["en"])
        mixed = self.st("115097", "Love Nature", "PTVUKLN", ["en", "en-GB"])
        ranked = gracenote.merge_candidates("US: Love Nature", [uk, mixed, us])
        self.assertEqual([s["station_id"] for s in ranked], ["52745", "115097", "109252"])
        cand = gracenote._candidate("US: Love Nature", uk, None, None)
        self.assertIn("UK feed", cand["reason"])

    def test_language_never_lowers_a_match(self):
        # Exact-name Spanish stations keep full confidence; language only breaks ties.
        tele = self.st("1", "Telemundo", "TELEMUN", ["es"])
        self.assertGreaterEqual(gracenote._candidate("US: Telemundo", tele, None, None)["confidence"], 0.95)
        espn = self.st("2", "ESPN", "ESPN", ["en"])
        dep = self.st("3", "ESPN Deportes", "ESPNDEP", ["es"])
        ranked = gracenote.merge_candidates("US: ESPN Deportes", [espn, dep])
        self.assertEqual([s["station_id"] for s in ranked], ["3", "2"])
        uk_own = self.st("4", "Love Nature", "LONAVM", ["en-GB"], outside=False)
        us = self.st("5", "Love Nature", "NATUR", ["en"])
        self.assertEqual([s["station_id"] for s in gracenote.merge_candidates("Love Nature", [us, uk_own])], ["4", "5"])

    def test_missing_brand_is_penalized(self):
        good = gracenote.name_score("Spectrum News 1 Hudson Valley NY", "Spectrum News 1 - Hudson Valley HD")
        wrong = gracenote.name_score("Spectrum News 1 Hudson Valley NY", "News 12 Hudson Valley")
        self.assertGreater(good, wrong + 0.2)
        self.assertLess(gracenote.name_score("NBC New York News", "SportsNet New York"),
                        gracenote.SUGGEST_THRESHOLD)

    def test_search_tries_run_together_name(self):
        urls = []

        def fake(url, timeout=None):
            urls.append(url)
            return [{"stationId": "111140", "callSign": "GUSTOTV", "name": "Gusto TV", "bcastLangs": ["en"]}] \
                if url.endswith("/GustoTV") else []
        with mock.patch.object(gracenote, "_get_json", fake):
            found = gracenote.search(CDVR, "Gusto TV")
        self.assertEqual([s["station_id"] for s in found], ["111140"])
        self.assertEqual(found[0]["langs"], ["en"])

    def test_one_failing_search_form_keeps_the_others(self):
        def fake(url, timeout=None):
            if "%22" in url:
                raise gracenote.GracenoteError("HTTP 503")
            return [{"stationId": "19339", "callSign": "MC07", "name": "Music Choice Hip-Hop Classics"}]
        with mock.patch.object(gracenote, "_get_json", fake):
            self.assertEqual(gracenote.search(CDVR, "Music Choice Hip-Hop Classics")[0]["station_id"], "19339")

    def test_retired_and_placeholder_records_are_never_offered(self):
        # Real Gracenote records (Dec 8, 2026): retired networks keep a "DNU" copy, shut-down feeds a placeholder.
        records = [self.st("47540", "DNU Universal Kids", "UKIDS"), self.st("2", "Universal Kids", "UKIDS"),
                   self.st("3", "Channel Not Available 1", "CNA1"), self.st("119496", "No longer available (EN)", "NLAEN"),
                   self.st("5", "Universal Kids East", "WDME-DNU")]
        fake = lambda url, q: [dict(r) for r in records]
        found = gracenote.global_candidates(CDVR, "Universal Kids", gracenote.Matcher({}), search_fn=fake)
        self.assertEqual([s["station_id"] for s in found], ["2"])
        # the same records in the user's own lineup: never matched, still known by id
        m = gracenote.Matcher({r["station_id"]: r for r in records})
        self.assertEqual([s["station_id"] for s in m.stations], ["2"])
        self.assertIn("47540", m.by_id)
        self.assertEqual(m.match("Universal Kids")[1]["station_id"], "2")
        self.assertEqual([s["station_id"] for s in gracenote.deep_search(CDVR, "Channel Not Available", search_fn=fake)],
                         [])

    def test_call_sign_in_a_name(self):
        for name, call in [("CBS 2 WCBS New York", ("WCBS", False)), ("NBC WNBC New York", ("WNBC", False)),
                           ("NBC 41 (KSHB)", ("KSHB", True)), ("US| WNYC", ("WNYC", True)), ("MTV", (None, False)),
                           ("WWE Network", (None, False)), ("FOX WWE", (None, False)), ("KBO League", (None, False)),
                           ("Nat Geo WILD", (None, False)), ("NBC WEST", (None, False))]:
            self.assertEqual(gracenote.name_callsign(name), call, name)
        wcbs = dict(self.st("10098", "WCBS", "WCBS", outside=False), affiliate="CBS")
        wnbc = dict(self.st("10991", "WNBC", "WNBC", outside=False), affiliate="NBC")
        war = dict(self.st("5", "WAR", "WAR", outside=False), affiliate="")
        news = self.st("2", "CBS News New York", "CBSNNY", outside=False)
        m = gracenote.Matcher([wcbs, wnbc, war, news])
        self.assertEqual(m.match("CBS 2 WCBS New York")[:2], ("matched", wcbs))
        self.assertEqual(m.match("US: NBC WNBC")[:2], ("matched", wnbc))
        # A capital word beside a network is only a hint: station WAR is no FOX affiliate.
        self.assertNotEqual(m.match("FOX WAR STORIES 4K")[1], war)
        self.assertEqual(gracenote.deep_queries("NBC 41 (KSHB)")[0], "KSHB")

    def test_tvg_id_call_sign_must_fit_the_named_network(self):
        wabc = dict(self.st("10003", "WABC", "WABC", outside=False), affiliate="ABC")
        wnbc = dict(self.st("10991", "WNBC", "WNBC", outside=False), affiliate="NBC")
        kunp = dict(self.st("9", "KUNP", "KUNP", outside=False), affiliate="")
        m = gracenote.Matcher([wabc, wnbc, kunp])
        self.assertNotEqual(m.match("NBC 4", tvg_id="WABC-DT.us")[1], wabc)
        self.assertEqual(m.match("ABC 7", tvg_id="WABC-DT.us")[:2], ("matched", wabc))
        self.assertEqual(m.match("WNBC", tvg_id="WABC-DT.us")[1], wnbc)            # the name's own call sign wins
        self.assertEqual(m.match("Channel 7", tvg_id="WABC-DT.us")[1], wabc)        # no network named: trusted
        self.assertNotEqual(m.match("US: CBS 4K", tvg_id="KUNP-DT.us")[1], kunp)
        fs1 = self.st("82547", "Fox Sports 1", "FS1", outside=False)
        kttv = dict(self.st("10", "KTTV", "KTTV", outside=False), affiliate="FOX")
        wfut = dict(self.st("11", "WFUT", "WFUT", outside=False), affiliate="UNIMAS")
        m2 = gracenote.Matcher([fs1, kttv, wfut])
        self.assertEqual(m2.match("Fox Sports 1", tvg_id="KTTV-DT.us")[1], fs1)    # the exact name wins
        self.assertEqual(m2.match("FOX 11", tvg_id="KTTV-DT.us")[1], kttv)
        self.assertNotEqual(m2.match("Univision 41", tvg_id="WFUT-DT.us")[1], wfut)
        result = gracenote._suggest_with(m, "NBC 4", "", "WABC-DT.us", 10, False, None)
        self.assertNotIn("call sign", " ".join(c["reason"] for c in result["candidates"]))
        # Out of market: the station's own record is checked, in or out of the lineups.
        outside_wnbc, outside_wabc = dict(wnbc, outside=True), dict(wabc, outside=True)
        self.assertIn("call sign WNBC", gracenote._candidate("NBC 4 New York", outside_wnbc, "WNBC", None, False)["reason"])
        self.assertNotIn("call sign", gracenote._candidate("NBC 4", outside_wabc, "WABC", None, False)["reason"])

    def test_call_sign_is_searched_first(self):
        asked = []
        kshb = self.st("20434", "KSHB", "KSHBDT")

        def fake(url, q):
            asked.append(q)
            return [dict(kshb)] if q == "KSHB" else []
        found = gracenote.global_candidates(CDVR, "NBC 41 (KSHB)", gracenote.Matcher({}), search_fn=fake)
        self.assertEqual(asked[0], "KSHB")
        self.assertEqual([s["station_id"] for s in found], ["20434"])

    def test_streaming_and_network_records_rank_last_on_a_tie(self):
        # Real Gracenote records: the streaming-only "NHL" and FOX's national record, which has no schedule.
        records = [dict(self.st("133288", "NHL", "NHL"), type="Streaming"),
                   dict(self.st("10212", "NHL Network", "FOXNET"), type="Network"),
                   self.st("58570", "NHL Network", "NHLNET")]
        fake = lambda url, q: [dict(r) for r in records]
        found = gracenote.global_candidates(CDVR, "NHL Network", gracenote.Matcher({}), search_fn=fake)
        self.assertEqual([s["station_id"] for s in found], ["58570", "133288", "10212"])
        merged = gracenote.merge_candidates("NHL Network", records)
        self.assertEqual([s["station_id"] for s in merged], ["58570", "133288", "10212"])

    def test_nyc_is_new_york(self):
        self.assertEqual(gracenote.tokens("News12+ New York"), gracenote.tokens("News 12+ NYC"))


class DeepSearchTests(unittest.TestCase):
    def test_queries_cover_spellings(self):
        qs = [q.lower() for q in gracenote.deep_queries("US: News12+ New York")]
        self.assertIn("news12+ nyc", qs)
        self.assertIn("news 12+ nyc", qs)
        self.assertNotIn("york", qs)
        self.assertLessEqual(len(qs), gracenote.DEEP_MAX_QUERIES)
        self.assertIn("gustotv", [q.lower() for q in gracenote.deep_queries("Gusto TV")])

    def test_deep_search_finds_station_only_one_spelling_returns(self):
        def fake(url, q):
            if "nyc" in q.lower():
                return [{"station_id": "112734", "call_sign": "N12PNYC", "name": "News 12+ NYC", "type": "Cable Only",
                         "affiliate": "", "logo": "", "langs": ["en"], "lineups": [], "countries": [], "outside": True}]
            return [{"station_id": "49603", "call_sign": "SNY", "name": "SportsNet New York", "type": "Cable Only",
                     "affiliate": "", "logo": "", "langs": ["en"], "lineups": [], "countries": [], "outside": True}]
        out = gracenote.deep_search(CDVR, "News12+ New York", search_fn=fake)
        self.assertEqual(out[0]["station_id"], "112734")
        self.assertTrue(all(c["reason"].startswith("deep search") for c in out))
