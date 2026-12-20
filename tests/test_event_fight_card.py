"""Tests for events.fight_card: a UFC slot's guide description says who is on the card (no network: ESPN is a
fake). The boards below are trimmed from ESPN's real mma/ufc scoreboard; the fighters are made up."""

import urllib.parse
import datetime
import os
import re
import tempfile
import unittest
from unittest import mock

from app import guide
from app.guide import events
from app.providers import catalog

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 12, 18, 0, tzinfo=UTC)          # Saturday 1 PM Eastern
VENUE = {"id": "5060", "fullName": "T-Mobile Arena", "address": {"city": "Las Vegas", "state": "NV", "country": "USA"}}


def bout(date, weight, first, second, rounds=3, belt=None):
    """One competition as the scoreboard lists a bout; ESPN's own order is not always 1 then 2."""
    champion = {"displayName": first, "shortName": first}
    if belt:
        champion["accolades"] = [{"id": "1", "name": belt, "type": "Belt"}]
    return {"id": "c-" + first, "date": date, "startDate": date, "type": {"id": "9", "abbreviation": weight},
            "venue": VENUE, "format": {"regulation": {"periods": rounds}},
            "competitors": [{"type": "athlete", "order": 2, "athlete": {"displayName": second}},
                            {"type": "athlete", "order": 1, "athlete": champion}]}


NUMBERED = {"id": "600", "name": "UFC 334: Otter vs. Badger", "shortName": "UFC 334", "date": "2026-12-12T22:00Z",
            "venues": [VENUE], "competitions": [
                bout("2026-12-12T22:00Z", "Flyweight", "Ada Ant", "Bea Bee"),
                bout("2026-12-12T22:00Z", "W Strawweight", "Mia Moth", "Wren Wasp"),
                bout("2026-12-13T00:00Z", "Bantamweight", "Vic Vole", "Sam Shrew"),
                bout("2026-12-13T00:00Z", "Catch Weight", "Ned Newt", "Finn Frog"),
                bout("2026-12-13T00:00Z", "Featherweight", "Rex Rook", "Jay Crow"),
                bout("2026-12-13T02:00Z", "W Flyweight", "Fay Fox", "Hana Hen"),
                bout("2026-12-13T02:00Z", "Welterweight", "Cal Cat", "Dov Dog", rounds=5),
                bout("2026-12-13T02:00Z", "Lightweight", "Oz Otter", "Bo Badger", rounds=5,
                     belt="UFC Lightweight Title")]}
FIGHT_NIGHT = {"id": "700", "name": "UFC Fight Night: Heron vs. Stoat", "shortName": "UFC Fight Night",
               "date": "2026-12-12T15:00Z", "venues": [VENUE], "competitions": [
                   bout("2026-12-12T15:00Z", "Middleweight", "Lou Lynx", "Mo Mole"),
                   bout("2026-12-12T15:00Z", "W Bantamweight", "Gia Gull", "Tess Tern"),
                   bout("2026-12-12T18:00Z", "Heavyweight", "Hal Heron", "Stu Stoat", rounds=5)]}
NFL = {"leagues": [{"name": "National Football League"}], "events": [{
    "id": "401", "name": "San Francisco 49ers at Seattle Seahawks", "date": "2026-12-13T01:00Z",
    "competitions": [{"competitors": [
        {"homeAway": "home", "team": {"displayName": "Seattle Seahawks", "logo": "http://logo/sea.png"}},
        {"homeAway": "away", "team": {"displayName": "San Francisco 49ers"}}],
        "venue": {"fullName": "Lumen Field", "address": {"city": "Seattle", "state": "WA"}}}]}]}

MAIN_CARD = ("Main event: Oz Otter vs. Bo Badger (Lightweight title). Also: Cal Cat vs. Dov Dog (Welterweight); "
             "Fay Fox vs. Hana Hen (Women's Flyweight). T-Mobile Arena, Las Vegas, NV.")
STREAMS = {}


def setUpModule():
    global _TMP, _PATCHES
    _TMP = tempfile.TemporaryDirectory()
    _PATCHES = [mock.patch.object(guide, "CACHE_DIR", _TMP.name),
                mock.patch.object(catalog, "load", lambda pid: {"streams": list(STREAMS.values())}),
                mock.patch.object(catalog, "find_stream", lambda pid, sid: STREAMS.get(str(sid))),
                mock.patch.object(events, "clock", lambda: NOW)]
    for patcher in _PATCHES:
        patcher.start()


def tearDownModule():
    for patcher in _PATCHES:
        patcher.stop()
    _TMP.cleanup()


def espn(*cards):
    """An online Espn whose mma/ufc board has these cards on Dec 12 and whose NFL board has one game."""
    def get_json(url):
        if "20261212" not in url:
            return {}
        if "/mma/ufc/" in url:
            return {"leagues": [{"name": "Ultimate Fighting Championship"}], "events": list(cards)}
        return NFL if "/football/nfl/" in url else {}
    return events.Espn(get_json=get_json)


def cfg_zone():
    import zoneinfo
    return zoneinfo.ZoneInfo("America/New_York")


def config():
    return {"timezone": "America/New_York", "channels_dvr": {"url": ""},
            "providers": [{"id": "p1", "name": "One", "groups": ["Events"],
                           "event_groups": {"Events": {"kind": "slots", "zone": "America/New_York"}}}],
            "channels": [{"id": 1, "uuid": "u1", "name": "Slot", "streams": [{"provider": "p1", "stream_id": "10"}],
                          "guide": {"mode": "xmltv", "station_id": "", "xmltv_id": ""}}],
            "lineups": [{"id": "main", "name": "Main", "channels": [1]}]}


def desc(name, source):
    """The description of the slot's program in the lineup XMLTV, with the stream named name."""
    STREAMS["10"] = {"stream_id": "10", "name": name, "group": "Events"}
    cfg = config()
    _chans, progs = events.entries(cfg, "main", NOW, guide=events.Guide(cfg, now=NOW, espn=source))
    before = [p for p in progs if events._NOT_A_PROGRAM.match(p.findtext("title"))]
    shown = [p for p in progs if p not in before]
    for soon in before:
        if "Main event" in (shown[0].findtext("desc") or ""):   # the hours before say when, then the card, once
            assert soon.findtext("desc").startswith("Starts ") and soon.findtext("desc").count("Main event") == 1
    return shown[0].findtext("desc")


class FightCardTests(unittest.TestCase):
    def test_espn_sports_schedule_keeps_named_bouts_and_their_weight_classes(self):
        from app.sports import sources
        g = sources._espn_game(NUMBERED, "mma", None)
        self.assertTrue(g["desc"].startswith("Main event: Oz Otter vs. Bo Badger (Lightweight title)."))
        self.assertIn("Cal Cat vs. Dov Dog (Welterweight)", g["desc"])
        self.assertIn("and 2 more", g["desc"])
        self.assertNotIn("T-Mobile Arena", g["desc"])  # the venue is added once, after merging

    def test_grid_uses_only_a_named_main_event_for_a_generic_card(self):
        desc = events.espn_card(NUMBERED)
        self.assertEqual(events.fight_subtitle("UFC 334", desc), "Oz Otter vs. Bo Badger")
        for title in ("UFC 334: Prelims", "UFC 334: Main Card", "Otter vs. Badger"):
            self.assertEqual(events.fight_subtitle(title, desc), title)
        incomplete = dict(NUMBERED, competitions=NUMBERED["competitions"][:-1] + [{"competitors": []}])
        for desc in (events.espn_card(incomplete), "Main event: Otter vs. TBA.", "Undercard: Lynx vs. Mole."):
            self.assertEqual(events.fight_subtitle("UFC 334", desc), "UFC 334")

    def setUp(self):
        STREAMS.clear()
        for f in ("event-resolved.json", "espn-days.json", "espn-days-at.json", "event-names.json",
                  "sportsdb-events.json", "whofights-events.json",
                  "sherdog-events.json", "trillertv-events.json", "floracing-events.json"):
            path = os.path.join(guide.cache_dir(), f)
            if os.path.exists(path):
                os.remove(path)

    def test_numbered_card_part_lists_its_bouts(self):
        both = espn(NUMBERED, FIGHT_NIGHT)
        self.assertEqual(desc("PPV 03: UFC 334 Main Card @ 12 Dec 10:00 PM ET", both), MAIN_CARD)
        self.assertEqual(desc("PPV 04: UFC 334 (Early Prelims) @ 12 Dec 05:00 PM ET", both),
                         "Bouts: Mia Moth vs. Wren Wasp (Women's Strawweight); Ada Ant vs. Bea Bee (Flyweight). "
                         "T-Mobile Arena, Las Vegas, NV. (Early Prelims)")

    def test_incomplete_main_event_does_not_promote_an_undercard_bout_in_the_slot(self):
        incomplete = dict(NUMBERED, competitions=NUMBERED["competitions"][:-1] + [{"competitors": []}])
        name = "PPV 03: UFC 334 Main Card @ 12 Dec 10:00 PM ET"
        expected = ("Bouts: Cal Cat vs. Dov Dog (Welterweight); Fay Fox vs. Hana Hen (Women's Flyweight). "
                    "T-Mobile Arena, Las Vegas, NV.")
        self.assertEqual(desc(name, espn(incomplete)), expected)
        cfg = config()
        self.assertEqual(events.stream_airing(cfg, cfg["providers"][0], STREAMS["10"], NOW)["desc"], expected)

    def test_whole_card_is_capped_and_the_same_everywhere(self):
        whole = ("Main event: Oz Otter vs. Bo Badger (Lightweight title). Also: Cal Cat vs. Dov Dog (Welterweight); "
                 "Fay Fox vs. Hana Hen (Women's Flyweight); Rex Rook vs. Jay Crow (Featherweight); "
                 "Ned Newt vs. Finn Frog (Catch Weight); Vic Vole vs. Sam Shrew (Bantamweight); and 2 more. "
                 "T-Mobile Arena, Las Vegas, NV.")
        name = "LIVE EVENT 27 - UFC 334: Multiview"
        self.assertEqual(desc(name, espn(NUMBERED, FIGHT_NIGHT)), whole)

        def never(url):
            raise AssertionError("the events-only rebuild asked ESPN")
        self.assertEqual(desc(name, events.Espn(get_json=never, offline=True)), whole)     # from the kept day
        cfg = config()
        self.assertEqual(events.stream_airing(cfg, cfg["providers"][0], STREAMS["10"], NOW)["desc"], whole)

    def test_fight_night(self):
        # A typo in the name, no fighter: the only card of the day.
        self.assertEqual(desc("LIVE EVENT 26 - 10am UFC Fight Nigh - Special Feed", espn(FIGHT_NIGHT)),
                         "Main event: Hal Heron vs. Stu Stoat (Heavyweight). Also: Gia Gull vs. Tess Tern "
                         "(Women's Bantamweight); Lou Lynx vs. Mo Mole (Middleweight). "
                         "T-Mobile Arena, Las Vegas, NV.")
        # A slot of a UFC group ("UFC 01:") is not card number 1: the name after it says which card.
        self.assertIn("Hal Heron vs. Stu Stoat", desc("UFC 01: UFC Fight Night: Heron vs. Stoat @ 12 Dec 01:00 PM ET",
                                                      espn(NUMBERED, FIGHT_NIGHT)))
        # Two cards that day: the fighter in the name says which, and the part which bouts.
        self.assertEqual(desc("ESPN+ 12: UFC Fight Night: Heron vs. Stoat (Prelims)", espn(NUMBERED, FIGHT_NIGHT)),
                         "Bouts: Gia Gull vs. Tess Tern (Women's Bantamweight); Lou Lynx vs. Mo Mole (Middleweight). "
                         "T-Mobile Arena, Las Vegas, NV. (Prelims)")

    def test_a_weigh_in_the_day_before_finds_its_numbered_card_in_the_kept_days(self):
        import zoneinfo
        source = espn(NUMBERED)
        source._day("20261212")     # the card's day was read by another lookup and kept
        now = NOW - datetime.timedelta(days=1)
        ny = zoneinfo.ZoneInfo("America/New_York")
        guide = events.Guide(config(), now=now, espn=source)
        weigh_in = events.parse("Paramount+ 03: UFC: UFC 334: Weigh-In Show @ 11 Dec 12:50 PM ET", ny, now)
        self.assertIn("Main event: Oz Otter vs. Bo Badger", events.fight_card(weigh_in, guide, now))
        as_slot = events.parse("UFC 334: Weigh-In Show @ 11 Dec 12:50 PM ET", ny, now)
        self.assertIn("Main event: Oz Otter vs. Bo Badger", events.fight_card(as_slot, guide, now))
        self.assertEqual(weigh_in["event"], "UFC 334: Weigh-In Show")    # the provider's "UFC:" tag adds nothing
        studio = events.parse("Paramount+ 04: cbssportshq: Just Football @ 11 Dec 01:00 PM ET", ny, now)
        self.assertEqual(studio["event"], "CBS Sports HQ: Just Football")
        other = events.parse("Paramount+ 03: UFC: UFC 999: Weigh-In Show @ 11 Dec 12:50 PM ET", ny, now)
        self.assertEqual(events.fight_card(other, guide, now), "")

    def test_an_event_only_its_name_describes_takes_thesportsdbs_listing(self):
        asked = []

        def get_json(url):
            asked.append(url.split("/json/")[1].split("/", 1)[1])
            if "eventsday" not in url:
                return {"event": None}
            return {"events": [
                {"strEvent": "Otto Otter vs Bill Badger", "strTimestamp": "2026-12-12T20:00:00", "strLeague": "Boxing",
                 "strDescriptionEN": "Two heavyweights meet at last. " + "More words. " * 60, "strVenue": "Otter Arena",
                 "strCity": "Riverton", "strThumb": "http://img/otter.jpg"},
                {"strEvent": "Otter Night 12", "strTimestamp": "2026-12-12T20:00:00"}]}
        STREAMS["10"] = {"stream_id": "10", "name": "LIVE EVENT 03 - 6pm Otter v Badger", "group": "Events"}
        cfg = config()
        guide = events.Guide(cfg, now=NOW, espn=espn())
        guide.sportsdb = events.Sportsdb("k", get_json=get_json)
        _chans, progs = events.entries(cfg, "main", NOW, guide=guide)
        airing = [p for p in progs if p.findtext("title") == "Otter v Badger"][0]
        self.assertTrue(airing.findtext("desc").startswith("Two heavyweights meet at last."))
        self.assertTrue(airing.findtext("desc").endswith("At Otter Arena, Riverton."))
        self.assertLess(len(airing.findtext("desc")), 460)
        self.assertEqual(airing.find("icon").get("src"), "http://img/otter.jpg")
        self.assertEqual(asked, ["searchevents.php?e=Otter%20vs%20Badger", "eventsday.php?d=2026-12-12&s=Fighting"])
        # Kept: a rebuild without the network (or the key) gives the same text and asks nothing.
        offline = events.Guide(cfg, now=NOW, espn=events.Espn(offline=True))
        _chans, again = events.entries(cfg, "main", NOW, guide=offline)
        self.assertEqual([p.findtext("desc") for p in again], [p.findtext("desc") for p in progs])
        self.assertEqual(len(asked), 2)
        # A name it does not know is asked once, then left alone until SPORTSDB_RETRY.
        STREAMS["10"] = {"stream_id": "10", "name": "LIVE EVENT 03 - 6pm Vole Night 12", "group": "Events"}
        for _ in range(2):
            guide = events.Guide(cfg, now=NOW, espn=espn())
            guide.sportsdb = events.Sportsdb("k", get_json=get_json)
            _chans, progs = events.entries(cfg, "main", NOW, guide=guide)
        self.assertEqual(len(asked), 4)   # one search and one day list, once
        self.assertEqual({p.findtext("desc") for p in progs if p.findtext("title") == "Vole Night 12"}, {"Vole Night 12"})

    def test_a_timed_card_picks_up_new_bouts_and_keeps_its_artwork(self):
        p = events.parse("LIVE EVENT 03 - 8pm Otter Cup 12", cfg_zone(), NOW, group_zone=cfg_zone())
        first = {"idEvent": "100", "strEvent": "Otter Cup 12", "strTimestamp": "2026-12-13T01:00:00Z",
                 "strVenue": "Arena", "strThumb": "https://img/poster.jpg"}
        more = dict(first, strDescriptionEN="Otter meets Badger.", strVenue="New Hall", strThumb=None)
        fetch = mock.Mock(return_value={"event": [first]})

        def refresh(hours, offline=False):
            when = NOW + datetime.timedelta(hours=hours)
            with mock.patch.object(events, "clock", return_value=when):
                return events.Sportsdb("k", get_json=fetch, offline=offline).event(p, when)

        old = refresh(0)
        fetch.return_value = {"event": [more]}
        self.assertEqual(refresh(1), old)
        self.assertEqual(refresh(6, offline=True), old)
        self.assertEqual(fetch.call_count, 1)
        fresh = refresh(6)
        self.assertEqual((fresh["desc"], fresh["image"], fresh["place"]),
                         ("Otter meets Badger.", "https://img/poster.jpg", "New Hall"))
        fetch.return_value = {"event": []}
        self.assertEqual(refresh(12), fresh)
        self.assertEqual(refresh(12, offline=True), fresh)
        self.assertEqual(fetch.call_count, 4)

    def test_retrying_a_missed_card_does_not_take_the_new_name_budget(self):
        slots = [events.parse("PPV 03: Otter Cup %d @ 12 Dec 08:00 PM ET" % n, cfg_zone(), NOW) for n in range(5)]
        first = events.Sportsdb("k", get_json=lambda url: {})
        for p in slots[:-1]:
            self.assertIsNone(first.event(p, NOW))
        later = NOW + datetime.timedelta(hours=6)
        with mock.patch.object(events, "clock", return_value=later):
            second = events.Sportsdb("k", get_json=lambda url: {})
            for p in slots:
                second.event(p, later)
        self.assertEqual((second._again, second._asked), (events.SPORTSDB_AGAIN, 1))

    def test_rechecking_known_cards_leaves_a_retry_for_a_miss_in_either_order(self):
        start = NOW + datetime.timedelta(hours=7)
        yesterday = NOW - datetime.timedelta(days=1)
        for cup, order in (("Otter", [0, 1, 2]), ("Vole", [2, 0, 1])):
            slots = [{"kind": "event", "event": "%s Cup %d" % (cup, i), "start": start} for i in range(10)]
            cards = [{"strEvent": p["event"], "strTimestamp": start.isoformat()} for p in slots]
            with mock.patch.object(events, "clock", return_value=yesterday):
                first = events.Sportsdb("k", get_json=lambda url: {"event": cards[:2]})
                self.assertEqual([bool(first.event(p, yesterday)) for p in slots[:3]], [True, True, False])

            fetch = mock.Mock(return_value={"event": [dict(c, strVenue="New Hall") for c in cards]})
            second = events.Sportsdb("k", get_json=fetch)
            found = {i: second.event(slots[i], NOW) for i in order}
            self.assertIsNotNone(found[2])     # yesterday's miss gets another chance
            self.assertEqual((found[0]["place"], found[1]["place"]), ("New Hall", ""))
            self.assertEqual([bool(second.event(p, NOW)) for p in slots[3:]], [True] * 6 + [False])
            self.assertEqual(fetch.call_count, 8)

    def test_an_existing_card_can_still_pick_up_the_schedules_picture(self):
        stream = {"stream_id": "10", "group": "Events", "name": "PPV 03: UFC 334 Main Card @ 12 Dec 10:00 PM ET"}
        cfg = config()
        memo = {("guide",): events.Guide(cfg, now=NOW, espn=espn(NUMBERED)),
                "event_details": {("p1", "10", stream["name"]): (0, 2 ** 40, "Short.", "https://img/ufc.jpg")}}
        airing = events.stream_airing(cfg, cfg["providers"][0], stream, NOW, memo)
        self.assertEqual((airing["desc"], airing["image"]), (MAIN_CARD, "https://img/ufc.jpg"))

    def search_ppv(self, title, clock, *timing, until=2 ** 40):
        cfg = config()
        name = "PPV 03: %s @ 12 Dec %s PM ET" % (title, clock)
        stream = {"stream_id": "10", "group": "Events", "name": name}
        memo = {"event_details": {("p1", "10", name): (0, until, "", "", "Combat", *timing)}}
        return events.stream_airing(cfg, cfg["providers"][0], stream, NOW, memo)

    def test_ppv_search_uses_the_broadcast_end_across_different_feed_starts(self):
        main = datetime.datetime(2026, 12, 13, 3, tzinfo=UTC)
        for minutes, estimate in ((173, (int(main.timestamp()) + 4 * 3600, True)), (271, None)):
            stop = main + datetime.timedelta(minutes=minutes)
            for title, clock, offset in (("UFC 334", "07:00", -180), ("UFC 334 Main Card", "10:00", 0),
                                         ("UFC 334", "10:15", 15)):
                with self.subTest(minutes=minutes, clock=clock):
                    airing = self.search_ppv(title, clock, estimate, int(stop.timestamp()))
                    self.assertEqual(airing["start"], main + datetime.timedelta(minutes=offset))
                    self.assertEqual(airing["stop"], stop)

    def test_ppv_search_keeps_other_programs_separate(self):
        end = int(NOW.timestamp()) + 12 * 3600 + 37 * 60
        for part in ("Prelims", "Main Card (Replay)", "Weigh-In", "Pre-Show", "Preview", "Analysis"):
            with self.subTest(part=part):
                airing = self.search_ppv("UFC 334 " + part, "08:00", None, end)
                self.assertEqual(airing["stop"], airing["start"] + datetime.timedelta(hours=events.GENERIC_HOURS))

    def test_ppv_search_falls_back_when_the_stop_is_unusable(self):
        main = datetime.datetime(2026, 12, 13, 3, tzinfo=UTC)
        fallback = main + datetime.timedelta(hours=4)
        estimate = (int(fallback.timestamp()), True)
        for timing in ((estimate,), (estimate, None), (estimate, "unknown"), (estimate, 10 ** 30),
                       (estimate, int(main.timestamp()) - 3 * 3600)):
            with self.subTest(timing=timing):
                self.assertEqual(self.search_ppv("UFC 334", "07:00", *timing)["stop"], fallback)
        old = self.search_ppv("UFC 334 Main Card", "10:00", None, int(main.timestamp()) + 900,
                              until=int(main.timestamp()) - 1)
        self.assertEqual(old["stop"], fallback)

    def test_a_slot_and_a_game_show_the_named_matches_before_the_card_is_cut(self):
        raw = "Semi Final Match\r\n??? vs. ???\r\n\r\n" * 6 + (
            "Tag Team Match\r\nA & B vs. C & D\r\n\r\nWorld Title Match\r\nOtter vs. Badger")
        source = events.Guide({}, now=NOW, espn=events.Espn(offline=True))
        source.sportsdb.event = lambda p, now: {"desc": raw, "place": "Arena", "image": "", "name": "Finals"}
        slot = events.parse("LIVE EVENT 03 - 8pm Finals", cfg_zone(), NOW, group_zone=cfg_zone())
        text, _ = events.event_blurb(slot, source, NOW)
        self.assertEqual(text, "World Title Match · Otter vs. Badger.\nTag Team Match · A & B vs. C & D.\nAt Arena.")
        self.assertEqual(events.event_description("Singles Match\nTBD vs. Badger", "Arena"), "At Arena.")

    def test_a_pair_of_start_times_is_only_stripped_for_the_fight_lookup(self):
        def fetch(url):
            return {"events": [{"strEvent": "Ada Ant vs Bea Bee", "strTimestamp": "2026-12-12T20:00:00",
                                "strVenue": "Hall"}]} if "eventsday" in url else {}
        slot = events.parse("LIVE EVENT 03 - 11:30am/2pm Ant v Bee", cfg_zone(), NOW, group_zone=cfg_zone())
        self.assertEqual(events.Sportsdb("k", get_json=fetch).event(slot, NOW)["place"], "Hall")
        self.assertEqual((slot["kind"], slot["event"]), ("untimed", "11:30am/2pm Ant v Bee"))

    def test_bkb_uses_only_the_matching_number_date_and_headliners(self):
        page = ('<span>Event</span><br><b style="color:red">BKB 63</b> FOXWOODS</span>'
                '<span>Date</span><br>Saturday - December 12, 2026</span>'
                '<span>Venue</span><br>Otter Hall, Riverton</span>'
                '<span>Headliners</span><br> ANT vs BEE</span>')
        get = mock.Mock(return_value=page)
        source = events.Bkb(get_text=get)
        slot = events.parse("LIVE EVENT 09 - 8pm BKB 63 Ant v Bee", cfg_zone(), NOW, group_zone=cfg_zone())
        self.assertIsNone(source.event(dict(slot, event="Boxing 63"), NOW))
        get.assert_not_called()
        card = source.event(slot, NOW)
        self.assertEqual(card["place"], "Otter Hall, Riverton")
        self.assertIn("Ant vs. Bee", card["desc"])
        self.assertEqual(events.Bkb(offline=True).event(slot, NOW), card)
        for opponent, expected in (("Vole", None), ("Bee", card)):
            name = "LIVE EVENT 09 - 8pm BKB 63 (Ant v %s) (English)" % opponent
            parsed = events.parse(name, cfg_zone(), NOW, group_zone=cfg_zone())
            self.assertEqual(source.event(parsed, NOW), expected)
        for bad in (dict(slot, event="BKB 63 Ant v Vole"), dict(slot, event="BKB 64"),
                    dict(slot, start=slot["start"] + datetime.timedelta(days=1))):
            self.assertIsNone(source.event(bad, NOW))
        get.assert_called_once_with("https://bkbbareknuckle.com/schedule/")

    def test_a_fight_card_no_other_source_knows_is_named_from_the_whofights_list(self):
        asked = []

        def get_json(url):
            asked.append(url)
            if url != events.WHOFIGHTS:
                return {}
            return [{"title": "OKFC 97: Heron vs. Stoat", "startsAt": "2026-12-13T00:00:00+00:00",
                     "promotion": {"name": "Otter Knuckle Fighting"}, "venue": "Otter Hall", "location": "Riverton"},
                    {"title": "OKFC 98: Wren vs. Finch", "startsAt": "2026-12-20T00:00:00+00:00"}, "junk"]
        STREAMS["10"] = {"stream_id": "10", "name": "LIVE EVENT 03 - 6pm OKFC 97", "group": "Events"}
        cfg = config()
        guide = events.Guide(cfg, now=NOW, espn=events.Espn(get_json=get_json))
        _chans, progs = events.entries(cfg, "main", NOW, guide=guide)
        want = "OKFC 97: Heron vs. Stoat. Otter Knuckle Fighting. At Otter Hall, Riverton."
        self.assertIn(want, [p.findtext("desc") for p in progs])
        self.assertEqual(asked.count(events.WHOFIGHTS), 1)
        # Within WHOFIGHTS_FRESH another online rebuild reads the kept copy.
        again = events.Guide(cfg, now=NOW, espn=events.Espn(get_json=get_json))
        self.assertIn(want, [p.findtext("desc") for p in events.entries(cfg, "main", NOW, guide=again)[1]])
        self.assertEqual(asked.count(events.WHOFIGHTS), 1)
        # Kept: an offline rebuild says the same and asks nothing; a server that fails leaves the kept copy.
        offline = events.Guide(cfg, now=NOW, espn=events.Espn(offline=True))
        self.assertIn(want, [p.findtext("desc") for p in events.entries(cfg, "main", NOW, guide=offline)[1]])
        later = NOW + datetime.timedelta(hours=7)
        down = events.Whofights(get_json=mock.Mock(side_effect=OSError("down")))
        with mock.patch.object(events, "clock", lambda: later):
            self.assertEqual(down.event(events.parse("LIVE EVENT 03 - 6pm OKFC 97", cfg_zone(), NOW, group_zone=cfg_zone()),
                                        NOW)["place"], "Otter Hall, Riverton")
        self.assertEqual(down.get_json.call_count, 1)
        with mock.patch.object(events, "clock", lambda: later):     # and the failure is not asked about again
            retry = events.Whofights(get_json=mock.Mock(side_effect=OSError("down")))
            retry._events()
        self.assertEqual(retry.get_json.call_count, 0)
        # The list drops a card once it starts: it stays from the kept copy while it airs.
        started = {"id": 9, "title": "OKFC 97: Heron vs. Stoat", "startsAt": (NOW - datetime.timedelta(hours=1)).isoformat()}
        answers = iter([[started], []])
        os.remove(os.path.join(_TMP.name, "whofights-events.json"))
        first = events.Whofights(get_json=lambda url: next(answers))
        with mock.patch.object(events, "clock", lambda: NOW - datetime.timedelta(hours=2)):
            first._events()
        with mock.patch.object(events, "clock", lambda: NOW + datetime.timedelta(hours=5)):
            self.assertEqual(events.Whofights(get_json=lambda url: next(answers))._events(), [started])
        # Two cards that fit are neither; the same card listed twice is one.
        card = {"id": 1, "title": "OKFC 97: Heron vs. Stoat Jr.", "startsAt": "2026-12-13T00:00:00+00:00"}
        slot = events.parse("LIVE EVENT 03 - 6pm OKFC 97", cfg_zone(), NOW, group_zone=cfg_zone())
        for listed, said in (([card, dict(card, id=2)], None), ([card, dict(card)], "OKFC 97: Heron vs. Stoat Jr.")):
            source = events.Whofights(offline=True)
            source._list = listed
            self.assertEqual((source.event(slot, NOW) or {}).get("desc"), said)

    def test_an_mma_card_lists_its_bouts_from_sherdog(self):
        row = ("<tr onclick=\"document.location='/events/%s';\"><meta itemprop=\"startDate\" content=\"%s\">"
               "<meta itemprop=\"name\" content=\"%s\"><span itemprop=\"location\">%s</span></tr>")
        listing = ('<a data-id="upcoming_tab"></a><a data-id="recentfights_tab"></a><div id="upcoming_tab">'
                   + row % ("OTTER-46-1", "2026-12-12T00:00:00+00:00", "OTTER 46 - Heron vs. Stoat", "Otter Arena, Riverton")
                   + row % ("OTTER-47-2", "2026-12-19T00:00:00+00:00", "OTTER 47", "Otter Arena, Riverton")
                   + '</div><div id="recentfights_tab">'
                   + row % ("OTTER-46-9", "2026-12-12T00:00:00+00:00", "OTTER 46 - Old", "Nowhere") + "</div>")
        bout = '<div itemprop="subEvent"><meta itemprop="name" content="%s"><span class="weight_class">%s</span></div>'
        card = "".join(bout % b for b in [("Hal Heron vs Sam Stoat", "Welterweight"), ("Wren A vs Finch B", "Flyweight"),
                                          ("Newt C vs Frog D", "")])
        asked = []

        def get_text(url):
            asked.append(url.replace(events.SHERDOG, ""))
            return listing if url.endswith("/events") else card
        STREAMS["10"] = {"stream_id": "10", "name": "LIVE EVENT 03 - 6pm Otter 46", "group": "Events"}
        cfg = config()
        guide = events.Guide(cfg, now=NOW, espn=espn())
        guide.sherdog = events.Sherdog(get_text=get_text)
        _chans, progs = events.entries(cfg, "main", NOW, guide=guide)
        want = ("OTTER 46 - Heron vs. Stoat. Main event: Hal Heron vs. Sam Stoat (Welterweight). "
                "Also: Wren A vs. Finch B (Flyweight); Newt C vs. Frog D. At Otter Arena, Riverton.")
        self.assertIn(want, [p.findtext("desc") for p in progs])
        self.assertEqual(asked, ["/events", "/events/OTTER-46-1"])
        # Kept: an offline rebuild and another online one within SHERDOG_FRESH say the same and ask nothing.
        for source in (events.Sherdog(offline=True), events.Sherdog(get_text=get_text)):
            guide = events.Guide(cfg, now=NOW, espn=events.Espn(offline=True))
            guide.sherdog = source
            self.assertIn(want, [p.findtext("desc") for p in events.entries(cfg, "main", NOW, guide=guide)[1]])
        self.assertEqual(len(asked), 2)
        # A long card is cut to a guide cell, the rest counted; and SHERDOG_PAGES pages a rebuild, no more.
        long_card = "".join(bout % ("Fighter %d Longname vs Opponent %d Longername" % (i, i), "Heavyweight")
                            for i in range(12))
        pages = mock.Mock(side_effect=lambda url: listing if url.endswith("/events") else long_card)
        with mock.patch.object(events, "clock", lambda: NOW + datetime.timedelta(hours=7)):
            source = events.Sherdog(get_text=pages)
            slot = events.parse("LIVE EVENT 03 - 6pm Otter 46", cfg_zone(), NOW, group_zone=cfg_zone())
            desc = source.event(slot, NOW)["desc"]
            self.assertLess(len(desc), 420)
            self.assertRegex(desc, r"Also: Fighter 1 .*; and \d+ more\.$")
            self.assertEqual(11, 1 + desc.count("; Fighter") + int(re.search(r"and (\d+) more", desc).group(1)))
            for n in range(8):
                source._card("/events/x-%d" % n)
            self.assertEqual(pages.call_count, 2 + events.SHERDOG_PAGES)    # the list, a card again, new cards
        os.remove(os.path.join(_TMP.name, "sherdog-events.json"))
        guide = events.Guide(cfg, now=NOW, espn=espn())
        guide.sherdog = events.Sherdog(get_text=get_text)
        events.entries(cfg, "main", NOW, guide=guide)
        # A promotion's name alone takes the one card of that day with its word; a sport's name takes none.
        source = events.Sherdog(offline=True)
        named = lambda name: source.event(events.parse("LIVE EVENT 03 - 8pm " + name, cfg_zone(), NOW, group_zone=cfg_zone()), NOW)
        source._kept = {"at": 0, "cards": {}, "events": [
            {"url": "/events/a", "start": "2026-12-12T00:00:00+00:00", "name": "BFC 13 - Badgerbred BareKnuckle MMA 13", "place": "Riverton"},
            {"url": "/events/b", "start": "2026-12-12T00:00:00+00:00", "name": "Boxing - Wren vs. Finch", "place": ""},
            {"url": "/events/c", "start": "2026-12-19T00:00:00+00:00", "name": "BFC 14 - Badgerbred BareKnuckle MMA 14", "place": ""}]}
        self.assertEqual(named("Badgerbred FC")["name"], "BFC 13 - Badgerbred BareKnuckle MMA 13")
        self.assertIsNone(named("Boxing Night"))
        self.assertIsNone(named("Molebred FC"))
        # A page whose markup changed, 7 hours on, leaves the kept card and waits before the next try.
        later = NOW + datetime.timedelta(hours=7)
        with mock.patch.object(events, "clock", lambda: later):
            broken = mock.Mock(return_value="<html>new design</html>")
            for _ in range(2):
                source = events.Sherdog(get_text=broken)
                slot = events.parse("LIVE EVENT 03 - 6pm Otter 46", cfg_zone(), NOW, group_zone=cfg_zone())
                self.assertIn("Main event: Hal Heron", source.event(slot, NOW)["desc"])
        self.assertEqual(broken.call_count, 2)     # the list once (which ends that rebuild), the card once

    def test_cage_fury_short_name_keeps_the_card_number(self):
        source = events.Sherdog(offline=True)
        source._kept = {"events": [{"url": "/events/1", "name": "CFFC 163 - Cage Fury Fighting Championships 163",
                                    "start": "2026-12-12T00:00:00+00:00"}], "cards": {}}
        slot = events.parse("LIVE EVENT 10 - 9pm Cage Fury FC 163", cfg_zone(), NOW, group_zone=cfg_zone())
        self.assertIn("CFFC 163", source.event(slot, NOW)["desc"])
        self.assertIsNone(source.event(dict(slot, event="Cage Fury FC 162"), NOW))

    def test_trillertv_does_not_repeat_the_promotion(self):
        source = events.Trillertv(offline=True)
        row = {"name": "BKFC 88", "start": NOW.isoformat(), "url": "/watch/88/"}
        with mock.patch.object(source, "_load", return_value={"events": [row]}), \
                mock.patch.object(source, "_page", return_value=row):
            day = NOW.astimezone(cfg_zone()).date()
            self.assertEqual(source.broadcast("BKFC", "Bkfc 88", day, cfg_zone()), (int(NOW.timestamp()), None))
            self.assertIsNone(source.broadcast("Other", "BKFC 88", day, cfg_zone()))

    def test_trillertv_billing_instead_of_repeating_the_address(self):
        page = {"desc": "Live Stream ✓ GCW ✓ LIVE 8PM ✓ Ant, Bee, Moth ✓ Otter Hall ✓ 42 River St",
                "place": "Otter Hall, 42 River St"}
        self.assertEqual(events.Trillertv()._text(page), "Featuring Ant, Bee, Moth.")

    def test_a_show_takes_its_promotions_words_from_trillertv(self):
        row = ('<li class="sch-item"><time datetime="%s">x</time><a href="https://www.trillertv.com/watch/%s/" '
               'data-vid="1"><span class="absolute inset-0"></span>%s</a></li>')
        listing = ("<ul>" + row % ("2026-12-12T23:00:00Z", "ocw-holly/1a", "OCW: Home for the Otters 2026")
                   + row % ("2026-12-13T23:00:00Z", "ocw-holly/2b", "OCW: Home for the Otters 2026")
                   + row % ("2026-12-12T23:30:00Z", "cricket/3c", "Otter tour of Badgerland, 1st Test") + "</ul>")
        page = ('<script type="application/ld+json">{"@type": "SportsEvent", "name": "OCW: Home for the Otters 2026",'
                ' "startDate": "2026-12-12T23:00:00Z", "image": "http://img/ocw.jpg", "description": "Official Live'
                ' Stream: \\u2713 Otter Wrestling \\u2713 The otters come home! A night of chaos. And then it trails\\u2026",'
                ' "location": [{"@type": "VirtualLocation"}, {"@type": "Place", "name": "Otter Hall",'
                ' "address": "1 River St, Riverton"}]}</script>')
        asked = []

        def get_text(url):
            asked.append(url.replace(events.Trillertv.HOST, ""))
            return listing if url.endswith("/schedule/") else page
        STREAMS["10"] = {"stream_id": "10", "name": "LIVE EVENT 03 - 6pm OCW Home for the Otters", "group": "Events"}
        cfg = config()
        guide = events.Guide(cfg, now=NOW, espn=espn())
        guide.trillertv = events.Trillertv(get_text=get_text)
        _chans, progs = events.entries(cfg, "main", NOW, guide=guide)
        want = "The otters come home! A night of chaos. At Otter Hall, 1 River St, Riverton."
        shown = [p for p in progs if p.findtext("desc") == want]
        self.assertTrue(shown, [p.findtext("desc") for p in progs])
        self.assertEqual(shown[0].find("icon").get("src"), "http://img/ocw.jpg")
        self.assertEqual(asked, ["/schedule/", "/watch/ocw-holly/1a/"])     # the next night's show is not near
        # Kept for an offline rebuild; a show at another hour, or a name too plain, is none.
        offline = events.Guide(cfg, now=NOW, espn=events.Espn(offline=True))
        self.assertIn(want, [p.findtext("desc") for p in events.entries(cfg, "main", NOW, guide=offline)[1]])
        source = events.Trillertv(offline=True)
        slot = lambda name: events.parse(name, cfg_zone(), NOW, group_zone=cfg_zone())
        self.assertIsNone(source.event(slot("LIVE EVENT 03 - 11am OCW Home for the Otters"), NOW))
        self.assertIsNone(source.event(slot("LIVE EVENT 03 - 6pm Wrestling"), NOW))
        self.assertEqual(len(asked), 2)
        # A show whose page was never read is no match: another source may know it.
        unread = events.Trillertv(offline=True)
        unread._load()["pages"].clear()
        self.assertIsNone(unread.event(slot("LIVE EVENT 03 - 6pm OCW Home for the Otters"), NOW))
        # 7 hours on the site is down: asked once, the kept show still serves, and "vs." ends no sentence.
        down = mock.Mock(side_effect=OSError("down"))
        with mock.patch.object(events, "clock", lambda: NOW + datetime.timedelta(hours=7)):
            for _ in range(2):
                source = events.Trillertv(get_text=down)
                self.assertTrue(source.event(slot("LIVE EVENT 03 - 6pm OCW Home for the Otters"), NOW)["desc"].startswith("The otters"))
        self.assertEqual(down.call_count, 2)     # the list once, then the show's page once
        self.assertEqual(source._text({"name": "N", "desc": "\u2713 A big night. Otter vs. Badger headline a stacked\u2026"}),
                         "A big night.")

    def test_a_race_night_takes_its_venue_from_floracing(self):
        loc = "<url><loc>https://www.floracing.com/events/%s</loc></url>"
        pages = {"/sitemap.xml": "<loc>https://www.floracing.com/sitemap-1.xml</loc>",
                 "/sitemap-1.xml": (loc % "11-2026-otter-night-of-champions" + loc % "11-2026-otter-night-of-champions/videos"
                                    + loc % "12-2026-otter-sprints-at-river-raceway" + loc % "13-2026-otter-sprints-at-badger-raceway"
                                    + loc % "14-2026-otter-sprints-at-vole-raceway" + loc % "15-2026-otter-sprints-at-newt-raceway"
                                    + loc % "9-2019-otter-night-of-champions"),
                 "/events/11-2026-otter-night-of-champions/information":
                     '<script type="application/ld+json">{"@type": "SportsEvent", "name": "2026 Otter Night of Champions",'
                     ' "startDate": "2026-12-12T23:30:00.000Z", "image": ["http://img/night.png"], "location": {"@type": "Place",'
                     ' "name": "The Otter Ballroom", "address": {"addressLocality": "Riverton", "addressRegion": "IN"}}}</script>'}
        asked = []

        def get_text(url):
            asked.append(url.replace(events.Floracing.HOST, ""))
            return pages[asked[-1]]
        STREAMS["10"] = {"stream_id": "10", "name": "LIVE EVENT 03 - 6pm Otter Night of Champions", "group": "Events"}
        cfg = config()
        guide = events.Guide(cfg, now=NOW, espn=espn())
        guide.floracing = events.Floracing(get_text=get_text)
        _chans, progs = events.entries(cfg, "main", NOW, guide=guide)
        want = "2026 Otter Night of Champions. At The Otter Ballroom, Riverton, IN."
        self.assertIn(want, [p.findtext("desc") for p in progs])
        self.assertEqual(asked, ["/sitemap.xml", "/sitemap-1.xml", "/events/11-2026-otter-night-of-champions/information"])
        # A series raced all season fits too many events to look up; the same night a day late is not that night.
        source = events.Floracing(offline=True)
        slot = lambda name: events.parse(name, cfg_zone(), NOW, group_zone=cfg_zone())
        self.assertIsNone(source.event(slot("LIVE EVENT 03 - 6pm Otter Sprints"), NOW))
        late = NOW + datetime.timedelta(days=1)
        again = events.parse("LIVE EVENT 03 - 6pm Otter Night of Champions", cfg_zone(), late, group_zone=cfg_zone())
        self.assertIsNone(source.event(again, late))
        # ... unless the event runs that long (a race weekend is one event page).
        source._load()["pages"]["/events/11-2026-otter-night-of-champions/information"]["end"] = "2026-12-14T04:59:59Z"
        self.assertIsNotNone(source.event(again, late))
        self.assertEqual(len(asked), 3)

    def test_thesportsdb_limits(self):
        ny = __import__("zoneinfo").ZoneInfo("America/New_York")
        listing = {"strEvent": "UFC Fight Night Heron vs Stoat", "strTimestamp": "2026-12-12T20:00:00"}
        asked = []

        def get_json(url):
            asked.append(urllib.parse.unquote(url.split("/json/")[1].split("/", 1)[1]))
            return {"events": [listing]} if "eventsday" in url else {}
        source = events.Sportsdb("k", get_json=get_json)
        parsed = lambda name: events.parse("LIVE EVENT 03 - 6pm " + name, ny, NOW, group_zone=ny)
        # A name with neither two sides nor a number is never taken for a longer listing; a day and a half off is none.
        self.assertIsNone(source.event(parsed("Fight Night"), NOW))
        self.assertIsNotNone(source.event(parsed("Heron v Stoat"), NOW))
        self.assertFalse(source._fits("Heron v Stoat", NOW + datetime.timedelta(days=3), listing))
        # Two listings of one name are two events: neither is taken.
        twice = events.Sportsdb("k", get_json=lambda url: {"events": [dict(listing, idEvent="1"),
                                                                      dict(listing, idEvent="2")]})
        self.assertIsNone(twice._ask("Heron v Stoat", NOW))   # asked directly: the name is kept above
        # A stream named by its address sends nothing.
        before = len(asked)
        self.assertIsNone(source.event(parsed("Boxing http://x.example/live/u/p/1.ts"), NOW))
        self.assertEqual(len(asked), before)
        # The leading words up to a number are asked too.
        source.event(parsed("Otter Fights 182 Wren v Finch"), NOW)
        self.assertIn("searchevents.php?e=Otter Fights 182", asked)
        # SPORTSDB_NAMES new names per rebuild, then nothing; a failure ends the asking and never logs the key.
        for i in range(10):
            source.event(parsed("Vole Bout %d Extra" % i), NOW)
        self.assertEqual(source._asked, events.SPORTSDB_NAMES)
        boom = events.Sportsdb("secretkey", get_json=mock.Mock(side_effect=OSError("http://x/secretkey/")))
        with self.assertLogs("coax", "WARNING") as logs:
            self.assertIsNone(boom.event(parsed("Newt v Frog"), NOW))
            self.assertIsNone(boom.event(parsed("Lynx v Mole"), NOW))
        self.assertEqual(boom.get_json.call_count, 1)
        self.assertNotIn("secretkey", "".join(logs.output))

    def test_no_match_leaves_the_entry_as_it_was(self):
        for name in ("LIVE EVENT 27 - UFC 999: Multiview",                    # a number no card has
                     "LIVE EVENT 26 - 10am UFC Fight Night",                  # two cards and nothing to choose by
                     "LIVE EVENT 28 - 10am Boxing: Lynx vs. Mole",            # not UFC
                     "UFC 999: Main Card @ 12 Dec 10:00 PM ET",               # the number as the slot's own
                     "LIVE EVENT 29 - 10am UFC Fight Night: Wren vs. Finch",  # fighters no card has
                     "NFL 01: 49ers at Seahawks @ 12 Dec 08:00 PM ET"):       # another sport's game
            with self.subTest(name=name):
                self.assertEqual(desc(name, espn(NUMBERED, FIGHT_NIGHT)), desc(name, espn()))

    def test_other_sports_games_are_untouched(self):
        game = events.board_games("football/nfl", NFL)[0]
        self.assertNotIn("card", game)
        self.assertEqual(game["sides"], ["San Francisco 49ers", "Seattle Seahawks"])
        card = events.board_games("mma/ufc", {"events": [NUMBERED]})[0]["card"]
        self.assertEqual(card[-1], {"fighters": ["Oz Otter", "Bo Badger"], "weight": "Lightweight", "title": True,
                                    "start": "2026-12-13T02:00Z"})


if __name__ == "__main__":
    unittest.main()
