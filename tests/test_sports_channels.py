"""app.sports.channels: the stored game channel pool, its identity, the channel dicts, fight cards, the overflow bell."""

import json
import os
import tempfile
import unittest
from unittest import mock

from app import config as configmod
from app.sports import channels, guide

NOW = 1797012000    # Fri Dec 11, 2026 18:00 UTC
H = 3600
SOCCER = "Unamerican Football"


def game(key, start, league="l/epl", teams=("t/a", "t/b"), sport=SOCCER, sources=(), stop=None, title=None):
    return {"key": key, "sport": sport, "league_key": league, "league": {"key": league, "name": "League"},
            "start": start, "stop": stop, "title": title or key,
            "teams": [{"key": t, "name": t.split("/")[-1].title(), "logo": "http://logo/%s" % t} for t in teams],
            "sources": [{"provider": p, "stream_id": s, "name": n, "provider_kind": "iptv"} for p, s, n in sources]}


def cfg(*entries):
    return {"sports": {"guide": [{"kind": k, "key": v} for k, v in entries]},
            "providers": [{"id": "p1"}, {"id": "p2"}]}


class Bell:
    def __init__(self):
        self.notes = []

    def note(self, kind, name, text, now=None):
        self.notes.append((kind, name, text))


class ChannelsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for patch in (mock.patch.object(configmod, "DATA_DIR", tmp.name), mock.patch.object(channels, "_owed", False)):
            patch.start()
            self.addCleanup(patch.stop)

    def stored(self):
        with open(channels.path(), encoding="utf-8") as f:
            return json.load(f)

    def test_due_game_is_stored_with_its_streams_ranked(self):
        g = game("g1", NOW + 2 * H, sources=[("p1", "11", "US: FOX 4K"), ("p1", "12", "US: FOX"),
                                             ("p2", "21", "Arsenal v Bournemouth"), ("p2", "22", "UHD Arsenal"),
                                             ("p1", "12", "US: FOX")])
        later = game("g2", NOW + 30 * H)        # from NOW + 6 h: not due yet
        out = channels.plan(cfg(("league", "l/epl")), NOW, games=[g, later])
        self.assertEqual(list(out), ["6000"])
        a = self.stored()["channels"]["6000"]
        self.assertEqual(a["game_key"], "g1")
        self.assertEqual((a["from"], a["end"], a["by"]), (NOW - 22 * H, NOW + 5 * H, "league"))
        self.assertEqual(a["name"], "B v A")      # [away, home]: home first
        # no 4K or UHD stream; matched order, each stream once
        self.assertEqual(a["streams"], [{"provider": "p1", "stream_id": "12"}, {"provider": "p2", "stream_id": "21"}])
        self.assertEqual(channels.held(), {"g1": 6000})

    def test_matched_stream_order_is_kept_across_providers(self):
        # match.find ranks proven streams before broadcaster guesses; the planner must not put a lower-priority
        # provider's guess first again.
        g1 = game("g1", NOW + 2 * H, sources=[("p2", "21", "Arsenal v Bournemouth"), ("p1", "12", "FOX")])
        out = channels.plan(cfg(("league", "l/epl")), NOW, games=[g1])
        self.assertEqual(out["6000"]["streams"], [{"provider": "p2", "stream_id": "21"},
                                                   {"provider": "p1", "stream_id": "12"}])

    def test_a_game_with_only_4k_streams_keeps_its_number_without_a_feed(self):
        channels.plan(cfg(("league", "l/epl")), NOW, games=[game("g1", NOW + 2 * H, sources=[("p1", "11", "US: FOX 4K")])])
        self.assertEqual(self.stored()["channels"]["6000"]["streams"], [])

    def test_channel_dict_has_every_key_the_readers_use(self):
        channels.plan(cfg(("league", "l/epl")), NOW, games=[game("g1", NOW + 2 * H, sources=[("p1", "12", "FOX")])])
        [ch] = channels.channels({}, NOW)
        # read by hub.tune/_candidates (id, uuid, name, enabled, streams), server.h_stream (uuid), output.m3u and
        # xmltv (id, uuid, number, name, logo, group, enabled, streams, guide.mode/station_id/xmltv_id/
        # xmltv_provider), hdhr (uuid), xcapi (id, logo, group)
        for k in ("id", "uuid", "number", "name", "group", "logo", "enabled", "streams", "guide"):
            self.assertIn(k, ch)
        self.assertEqual(set(ch) - set(configmod.default_channel()), {"game", "game_number"})
        self.assertEqual((ch["id"], ch["uuid"], ch["number"], ch["group"], ch["enabled"], ch["game_number"]),
                         ("900000000", "game-6000", "6000", "Sports Events", True, 6000))
        self.assertEqual(ch["guide"], {"mode": "xmltv", "station_id": "", "xmltv_id": "coax-game-6000",
                                       "xmltv_provider": "", "reviewed": False})
        self.assertEqual(ch["streams"], [{"provider": "p1", "stream_id": "12"}])
        self.assertEqual(ch["logo"], "http://logo/t/b")
        self.assertEqual(set(ch["game"]), {"key", "start", "end", "sport", "league", "teams", "parts", "info"})
        self.assertEqual(ch["game"]["league"], {"key": "l/epl", "name": "League"})
        self.assertEqual(channels.find({}, uuid="game-6000", now=NOW)["id"], "900000000")
        self.assertEqual(channels.find({}, id=900000000, now=NOW)["uuid"], "game-6000")
        self.assertIsNone(channels.find({}, uuid="game-6001", now=NOW))
        self.assertIsNone(channels.find({}, uuid="game-6000", now=NOW + 6 * H))     # past its end

    def test_guide_rebuilt_only_when_the_stored_channels_change(self):
        g1 = game("g1", NOW + 2 * H)
        follows = cfg(("league", "l/epl"))
        with mock.patch("app.guide.xmltv.refresh_events") as refresh:
            channels.plan(follows, NOW - 23 * H, games=[g1])        # not due yet: nothing stored
            self.assertEqual(refresh.call_count, 0)
            channels.plan(follows, NOW, games=[g1])                 # due: a new game channel
            self.assertEqual(refresh.call_count, 1)
            self.assertIs(refresh.call_args[0][0], follows)
            channels.plan(follows, NOW + 60, games=[g1])            # nothing changed
            self.assertEqual(refresh.call_count, 1)
            channels.plan(follows, NOW + 5 * H, games=[g1])         # ended: dropped
            self.assertEqual(refresh.call_count, 2)
            refresh.side_effect = OSError("disk")
            channels.plan(follows, NOW + 6 * H, games=[game("g2", NOW + 7 * H)])   # a failure never raises
            self.assertEqual(refresh.call_count, 3)
            refresh.side_effect = None
            channels.plan(follows, NOW + 6 * H + 60, games=[game("g2", NOW + 7 * H)])   # unchanged: tried again
            self.assertEqual(refresh.call_count, 4)
            channels.plan(follows, NOW + 6 * H + 120, games=[game("g2", NOW + 7 * H)])  # done: no more
            self.assertEqual(refresh.call_count, 4)

    def test_a_postponed_game_keeps_its_number_and_never_shares_it(self):
        follows = cfg(("league", "l/epl"))
        channels.plan(follows, NOW, games=[game("a", NOW + 2 * H)])
        # a moves three days on; b, due now, ends before a's new window opens
        out = channels.plan(follows, NOW + 60, games=[game("a", NOW + 72 * H), game("b", NOW + 3 * H)])
        self.assertEqual({n: a["game_key"] for n, a in out.items()}, {"6000": "a", "6001": "b"})

    def test_a_follow_added_mid_window_never_moves_a_numbered_game(self):
        late = game("late", NOW + 10 * H)
        channels.plan(cfg(("league", "l/epl")), NOW, games=[late])
        early = game("early", NOW + 2 * H, league="l/cup", teams=("t/a", "t/z"))
        follows = cfg(("league", "l/epl"), ("team", "t/a"))
        out = channels.plan(follows, NOW + 60, games=[late, early])
        self.assertEqual({n: a["game_key"] for n, a in out.items()}, {"6000": "late", "6001": "early"})
        # the Sports page plans from the stored numbers too, so it says the same
        page = guide.plan([late, early], follows, NOW + 60, held=channels.held())
        self.assertEqual((page["late"]["channel"], page["early"]["channel"]), (6000, 6001))

    def test_dropped_after_its_end_or_when_no_longer_followed_and_next_game_is_another_channel(self):
        g1 = game("g1", NOW + 2 * H)
        channels.plan(cfg(("league", "l/epl")), NOW, games=[g1])
        self.assertEqual(list(channels.plan(cfg(("league", "l/epl")), NOW + 5 * H - 1, games=[g1])), ["6000"])
        self.assertEqual(self.stored()["channels"]["6000"]["channel_id"], 900000000)    # a game keeps its id
        self.assertEqual(channels.plan(cfg(("league", "l/epl")), NOW + 5 * H, games=[g1]), {})
        g2 = game("g2", NOW + 20 * H)
        channels.plan(cfg(("league", "l/epl")), NOW + 5 * H, games=[g2])
        [ch] = channels.channels({}, NOW + 5 * H)
        self.assertEqual((ch["number"], ch["id"]), ("6000", "900000001"))   # same number, another hub channel
        self.assertEqual(channels.plan(cfg(), NOW + 5 * H, games=[g2]), {})
        self.assertEqual(self.stored()["channels"], {})
        self.assertEqual(self.stored()["next_id"], 900000002)     # ids are never handed out again

    def test_dropped_when_its_session_is_no_longer_picked(self):
        fp1 = game("fp1", NOW + 2 * H, league="l/f1", teams=(), sport="Motorsport", title="Miami Grand Prix Practice 1")
        race = game("race", NOW + 20 * H, league="l/f1", teams=(), sport="Motorsport", title="Miami Grand Prix")
        c = cfg(("league", "l/f1"))
        self.assertEqual(set(channels.plan(c, NOW, games=[fp1, race])), {"6000", "6001"})
        c["sports"]["guide"][0]["sessions"] = ["race"]
        # even when the index no longer lists it: the stored game is judged by its own stored sport and title
        for games in ([fp1, race], [race]):
            out = channels.plan(c, NOW + 60, games=games)
            self.assertEqual({n: a["game_key"] for n, a in out.items()}, {"6001": "race"})

    def test_an_untimed_game_never_gets_a_channel_or_a_bell_note(self):
        f2 = dict(game("f2", NOW + 2 * H, league="l/f2", teams=(), sport="Motorsport", title="Sprint Race"),
                  timed=False)
        bell = Bell()
        self.assertEqual(channels.plan(cfg(("league", "l/f2")), NOW, bell, games=[f2]), {})
        self.assertEqual(channels.plan(cfg(("league", "l/f2")), NOW + 2 * H, bell, games=[f2]), {})
        self.assertEqual(bell.notes, [])

    def test_a_game_espn_marks_final_ends_at_the_next_plan_never_before_its_expected_end(self):
        c = cfg(("league", "l/epl"))
        g1 = game("g1", NOW)                                        # football: expected end NOW + 2 h
        channels.plan(c, NOW, games=[g1])
        over = dict(g1, final=True)
        out = channels.plan(c, NOW + 1.8 * H, games=[over])         # final early: the post-game stays
        self.assertEqual(out["6000"]["end"], NOW + 2 * H)
        self.assertEqual(len(channels.channels({}, NOW + 2 * H - 1)), 1)
        self.assertEqual(channels.channels({}, NOW + 2 * H), [])
        # the index no longer lists it: still final, never back for the overtime
        self.assertEqual(channels.plan(c, NOW + 2 * H, games=[]), {})
        channels.plan(c, NOW, games=[g1])                           # without a status: start + 2 h + overtime
        self.assertEqual(list(channels.plan(c, NOW + 3 * H - 1, games=[g1])), ["6000"])
        self.assertEqual(channels.plan(c, NOW + 2.5 * H, games=[over]), {})     # final after the expected end

    def test_kept_when_the_index_drops_the_game_mid_window(self):
        nfl = game("nfl", NOW - 3.5 * H, sport="American Football", sources=[("p1", "7", "NFL")])
        channels.plan(cfg(("team", "t/a")), NOW - 4 * H, games=[nfl])
        # the index forgets a game 3 h after its start, and an unreadable index reads as no games
        self.assertEqual(channels.plan(cfg(("team", "t/a")), NOW, games=[])["6000"]["streams"],
                         [{"provider": "p1", "stream_id": "7"}])
        self.assertEqual(channels.plan(cfg(("team", "t/a")), NOW + H - 1, games=[])["6000"]["game_key"], "nfl")
        self.assertEqual(channels.plan(cfg(("team", "t/a")), NOW + H, games=[]), {})      # 3.5 h + 1 h overtime
        channels.plan(cfg(("team", "t/a")), NOW - 4 * H, games=[nfl])
        self.assertEqual(channels.plan(cfg(("team", "t/other")), NOW, games=[]), {})   # its team no longer followed

    def test_with_stored_adds_the_games_the_index_dropped(self):
        nfl = game("nfl", NOW - 3.5 * H, sport="American Football")
        channels.plan(cfg(("team", "t/a")), NOW - 4 * H, games=[nfl])
        self.assertEqual([g["key"] for g in channels.with_stored([])], ["nfl"])
        self.assertEqual([g["key"] for g in channels.with_stored([nfl])], ["nfl"])          # never twice
        # the page's plan then keeps 6000 for it, and a new game takes 6001
        new = game("new", NOW + 2 * H, teams=("t/a", "t/c"))
        page = guide.plan(channels.with_stored([new]), cfg(("team", "t/a")), NOW, held=channels.held())
        self.assertEqual((page["nfl"]["channel"], page["new"]["channel"]), (6000, 6001))

    def test_fastchannels_removed_after_matching_drops_only_the_dead_game_feed(self):
        c = cfg(("league", "l/epl"))
        c["providers"][0]["type"] = "fastchannels"
        g = game("game", NOW, sources=[("p1", "1", "NHL Network"), ("p1", "2", "NHL HD"), ("p2", "3", "Backup")])
        with mock.patch("app.providers.catalog.load", return_value=None):
            self.assertEqual(len(channels.plan(c, NOW, games=[g])["6000"]["streams"]), 3)
        with mock.patch("app.providers.catalog.load", return_value={"streams": [{"stream_id": "2"}]}):
            refs = channels.plan(c, NOW, games=[g])["6000"]["streams"]
        self.assertEqual([r["stream_id"] for r in refs], ["2", "3"])
        for reason in ("Dead", "NotAuthorized", "inactive"):
            rows = [{"stream_id": "1", "fc_state": reason}, {"stream_id": "2", "fc_state": ""}]
            with mock.patch("app.providers.catalog.load", return_value={"streams": rows}):
                self.assertEqual(channels.plan(c, NOW, games=[g])["6000"]["streams"], refs)


        with mock.patch("app.providers.catalog.load", return_value={"streams": [{"stream_id": "1"}, {"stream_id": "2"}]}):
            restored = channels.plan(c, NOW, games=[])["6000"]["streams"]
        self.assertEqual([r["stream_id"] for r in restored], ["1", "2", "3"])

    def test_a_source_found_later_joins_and_no_source_keeps_the_channel(self):
        g = game("g1", NOW + 2 * H)
        self.assertEqual(channels.plan(cfg(("league", "l/epl")), NOW, games=[g])["6000"]["streams"], [])
        found = dict(g, sources=[{"provider": "p2", "stream_id": 9, "name": "A v B"}])
        self.assertEqual(channels.plan(cfg(("league", "l/epl")), NOW + 60, games=[found])["6000"]["streams"],
                         [{"provider": "p2", "stream_id": "9"}])

    def test_a_fight_card_is_one_channel_and_keeps_its_key(self):
        def part(key, h, name, **kw):
            return game(key, NOW + h * H, league="l/ufc", teams=(), sport="Combat", title="UFC 334: " + name, **kw)
        prelims = part("prelims", 4, "Prelims", sources=[("p1", "1", "UFC Prelims")])
        main = part("main", 6, "Main Card", sources=[("p2", "2", "UFC Main Card")])
        out = channels.plan(cfg(("league", "l/ufc")), NOW, games=[prelims, main])
        self.assertEqual(list(out), ["6000"])
        a = out["6000"]
        self.assertEqual((a["game_key"], a["name"], a["end"]), ("prelims", "UFC 334", NOW + 10 * H))
        self.assertEqual([p["key"] for p in a["parts"]], ["prelims", "main"])
        self.assertEqual(a["streams"], [{"provider": "p1", "stream_id": "1"}, {"provider": "p2", "stream_id": "2"}])
        # the early prelims show up later: they join the card, which keeps its key and so its hub channel
        early = part("early", 2, "Early Prelims")
        out = channels.plan(cfg(("league", "l/ufc")), NOW + 60, games=[early, prelims, main])
        self.assertEqual(list(out), ["6000"])
        self.assertEqual(out["6000"]["game_key"], "prelims")
        self.assertEqual([p["key"] for p in out["6000"]["parts"]], ["early", "prelims", "main"])

    def test_card_merges_proofs_then_provider_priority_across_parts(self):
        def part(key, h, name):
            return game(key, NOW + h * H, league="l/ufc", teams=(), sport="Combat", title="UFC 335: " + name)
        prelims = part("prelims", 4, "Prelims")
        main = part("main", 6, "Main Card")
        prelims["sources"] = [{"provider": "p2", "stream_id": "21", "name": "Fight A", "evidence": False},
                              {"provider": "p2", "stream_id": "22", "name": "FOX", "evidence": False}]
        main["sources"] = [{"provider": "p1", "stream_id": "11", "name": "Fight B", "evidence": True},
                           {"provider": "p2", "stream_id": "21", "name": "Fight A", "evidence": True},
                           {"provider": "p1", "stream_id": "12", "name": "ESPN", "evidence": False}]
        out = channels.plan(cfg(("league", "l/ufc")), NOW, games=[prelims, main])
        self.assertEqual([s["stream_id"] for s in out["6000"]["streams"]], ["11", "21", "12", "22"])
        # Stored refs (no evidence or name) keep their stored order ahead of fresh broadcaster guesses.
        stored_then_guess = [{"sources": [{"provider": "p2", "stream_id": "99"}]},
                             {"sources": [{"provider": "p1", "stream_id": "12", "name": "ESPN", "evidence": False}]}]
        streams = channels._streams(stored_then_guess, cfg(("league", "l/ufc")))
        self.assertEqual([r["stream_id"] for r in streams], ["99", "12"])
        # A stored ref proven by another part ranks with proofs by provider priority, not stored position.
        stored_proven = [{"sources": [{"provider": "p2", "stream_id": "99"}]},
                         {"sources": [{"provider": "p1", "stream_id": "11", "name": "Fight", "evidence": True}]}]
        streams = channels._streams(stored_proven, cfg(("league", "l/ufc")))
        self.assertEqual([r["stream_id"] for r in streams], ["11", "99"])
        # A proof on a duplicate stored ref still counts for that stream.
        stored_dup = [{"sources": [{"provider": "p2", "stream_id": "99"}, {"provider": "p2", "stream_id": "98"}]},
                      {"sources": [{"provider": "p2", "stream_id": "98", "name": "Fight", "evidence": True}]}]
        streams = channels._streams(stored_dup, cfg(("league", "l/ufc")))
        self.assertEqual([r["stream_id"] for r in streams], ["98", "99"])
        # The proof's own within-part position breaks a same-provider tie, not its earlier guess position.
        same_provider = [{"sources": [{"provider": "p1", "stream_id": "z", "name": "Z", "evidence": False},
                                      {"provider": "p1", "stream_id": "w", "name": "W", "evidence": False},
                                      {"provider": "p1", "stream_id": "x", "name": "X", "evidence": False}]},
                         {"sources": [{"provider": "p1", "stream_id": "x", "name": "X", "evidence": True},
                                      {"provider": "p1", "stream_id": "y", "name": "Y", "evidence": True}]}]
        streams = channels._streams(same_provider, cfg(("league", "l/ufc")))
        self.assertEqual([r["stream_id"] for r in streams], ["x", "y", "z", "w"])
        # Same-provider proofs in different parts use part order, then within-part position.
        across_parts = [{"sources": [{"provider": "p1", "stream_id": "b", "name": "B", "evidence": True}]},
                        {"sources": [{"provider": "p1", "stream_id": "a", "name": "A", "evidence": True}]}]
        streams = channels._streams(across_parts, cfg(("league", "l/ufc")))
        self.assertEqual([r["stream_id"] for r in streams], ["b", "a"])
        # Evidence on a later copy makes the stream a guess in either part order, not a stored ref ahead of guesses.
        stored_then_guess = [{"sources": [{"provider": "p1", "stream_id": "a"}]},
                             {"sources": [{"provider": "p1", "stream_id": "a", "name": "A", "evidence": False},
                                          {"provider": "p1", "stream_id": "b", "name": "B", "evidence": True}]}]
        guess_then_stored = [stored_then_guess[1], stored_then_guess[0]]
        for parts in (stored_then_guess, guess_then_stored):
            self.assertEqual([r["stream_id"] for r in channels._streams(parts, cfg(("league", "l/ufc")))], ["b", "a"])

    def test_main_start_survives_a_missing_schedule_without_moving_the_full_card(self):
        c = cfg(("league", "l/boxing"))
        card = game("fight", NOW, league="l/boxing", teams=(), sport="Combat", title="Devin Haney vs Liam Paro")
        card["main_start"] = NOW + 3 * H
        channels.plan(c, NOW, games=[card])
        channels.plan(c, NOW + H, games=[])
        part, = self.stored()["channels"]["6000"]["parts"]
        self.assertEqual((part["start"], part["main_start"]), (NOW, NOW + 3 * H))
        self.assertEqual(channels.with_stored([])[0]["main_start"], NOW + 3 * H)

    def test_saved_card_preserves_the_broadcast_end_and_takes_a_correction(self):
        c = cfg(("league", "l/boxing"))
        card = game("fight", NOW, league="l/boxing", teams=(), sport="Combat", title="Devin Haney vs Liam Paro")
        card.update(main_start=NOW + 3 * H, guide_stop=NOW + 9 * H)
        saved = channels.plan(c, NOW, games=[card])["6000"]
        self.assertEqual((saved["start"], saved["end"]), (NOW, NOW + 9 * H))
        self.assertEqual(channels.with_stored([])[0]["guide_stop"], NOW + 9 * H)
        stop = NOW + 5 * H + 17
        channels.plan(c, NOW + H, games=[dict(card, guide_stop=stop)])
        saved = channels.plan(c, stop - 1, games=[])["6000"]
        self.assertEqual((saved["end"], saved["parts"][0]["guide_stop"]), (stop, stop))
        self.assertEqual(channels.plan(c, stop, games=[]), {})

    def test_a_fight_cards_parts_keep_their_own_pictures_and_descriptions(self):
        from app.guide import xmltv
        c = cfg(("league", "l/ufc"))
        c["lineups"] = [{"id": "main", "guide": "xmltv", "channels": []}]
        prelims = game("first", NOW + H, league="l/ufc", teams=(), sport="Combat", title="UFC 334 Prelims")
        main = dict(prelims, start=NOW + 3 * H, key="second", title="UFC 334 Main Card")
        prelims["details"] = {"desc": "Early fights.", "image": "https://img/early.jpg"}
        main["details"] = {"desc": "A championship bout.", "image": "https://img/main.jpg"}
        for games in ([prelims, main], []):
            channels.plan(c, NOW, games=games)
            _, programs = xmltv.game_entries(c, "main", now=NOW)
            self.assertEqual([(p.findtext("desc"), p.find("icon").get("src")) for p in programs[1:]],
                             [("Early fights.", "https://img/early.jpg"), ("A championship bout.", "https://img/main.jpg")])

    def test_retained_main_card_never_inherits_late_prelim_details(self):
        c = cfg(("league", "l/ufc"))
        main = game("main", NOW + 3 * H, league="l/ufc", teams=(), sport="Combat", title="UFC 334 Main Card")
        prelims = dict(main, start=NOW + H, key="first", title="UFC 334 Prelims", details={"desc": "Early fights."})
        for games in ([main], [prelims, main], [prelims]):
            card = channels.plan(c, NOW, games=games)["6000"]
        self.assertEqual(card["game_key"], "main")
        self.assertEqual([p.get("info", {}).get("desc") for p in card["parts"]], ["Early fights.", None])

    def test_overflow_rings_the_bell_once_per_game(self):
        many = [game("l%02d" % i, NOW + 30 * H + i * 60, teams=("t/x%d" % i, "t/y%d" % i)) for i in range(51)]
        bell = Bell()
        channels.plan(cfg(("league", "l/epl")), NOW, bell, games=many)
        self.assertEqual(len(bell.notes), 1)
        kind, name, text = bell.notes[0]
        self.assertEqual((kind, name), ("overflow", "Y50 v X50"))
        self.assertIn("Y50 v X50 (", text)
        self.assertIn("there would be more than 50 game channels in 24 hours", text)
        channels.plan(cfg(("league", "l/epl")), NOW + 60, bell, games=many)
        self.assertEqual(len(bell.notes), 1)                       # never again for the same game
        self.assertIn("l50", self.stored()["notified"])
        # without a bell nothing is marked as told
        os.unlink(channels.path())
        channels.plan(cfg(("league", "l/epl")), NOW, games=many)
        self.assertEqual(channels._load()["notified"], {})

    def test_overflow_note_reaches_the_real_bell(self):
        from app.feedhealth import FeedHealth
        bell = FeedHealth(None, configmod.DATA_DIR)
        many = [game("l%02d" % i, NOW + 30 * H + i * 60, teams=("t/x%d" % i, "t/y%d" % i)) for i in range(51)]
        channels.plan(cfg(("league", "l/epl")), NOW, bell, games=many)
        [note] = bell.list()["items"]
        self.assertEqual((note["kind"], note["channel"], note["undo"], note["read"]), ("overflow", "Y50 v X50", None,
                                                                                      False))
        self.assertEqual(FeedHealth(None, configmod.DATA_DIR).list()["unread"], 1)     # saved

    def test_unchanged_plan_does_not_write(self):
        g = game("g1", NOW + 2 * H)
        channels.plan(cfg(("league", "l/epl")), NOW, games=[g])
        before = os.stat(channels.path()).st_mtime_ns
        with mock.patch.object(configmod, "atomic_write") as write:
            channels.plan(cfg(("league", "l/epl")), NOW + 60, games=[g])
        write.assert_not_called()
        self.assertEqual(os.stat(channels.path()).st_mtime_ns, before)


if __name__ == "__main__":
    unittest.main()


class SportsWorkerTest(unittest.TestCase):
    def test_a_failed_pass_never_ends_the_worker(self):
        from app import main

        class Stop(BaseException):
            pass

        class NeverWoken:
            def set(self):
                pass

            def clear(self):
                pass

            def wait(self, _seconds):
                return False            # the hourly timer always expires at once here

        fake, threads, calls = mock.Mock(), [], []

        def imports(_name):
            calls.append(_name)
            if len(calls) == 1:
                raise OSError("io")     # the first pass cannot even import: logged, not fatal
            if len(calls) > 4:
                raise Stop()            # enough: end the worker the way the test's clock would
            return fake
        with mock.patch.object(main.threading, "Thread", side_effect=lambda **kw: threads.append(kw) or mock.Mock()):
            main.start_sports(mock.Mock(), first=0, every=1)
        with mock.patch.object(main.threading, "Event", NeverWoken), \
                mock.patch.object(main.importlib, "import_module", side_effect=imports), \
                mock.patch.object(main.time, "sleep", lambda _s: None), \
                self.assertLogs("coax", "ERROR"), self.assertRaises(Stop):
            threads[0]["target"]()
        self.assertEqual(fake.refresh.call_count, 1)    # the pass after the failure ran
        self.assertEqual(fake.plan.call_count, 1)

    def test_config_saves_do_not_put_off_the_hourly_refresh(self):
        from app import main

        class Stop(BaseException):
            pass

        clock = [0.0]

        class AlwaysWoken:              # a config save arrives every 20 minutes, for ever
            def set(self):
                pass

            def clear(self):
                pass

            def wait(self, seconds):
                if seconds <= 0:
                    return False
                clock[0] += min(seconds, 1200)
                return seconds > 1200

        fake, threads = mock.Mock(), []
        fake.refresh.side_effect = [None, Stop()]
        with mock.patch.object(main.threading, "Thread", side_effect=lambda **kw: threads.append(kw) or mock.Mock()):
            main.start_sports(mock.Mock(), first=0, every=3600)
        with mock.patch.object(main.threading, "Event", AlwaysWoken), \
                mock.patch.object(main.importlib, "import_module", return_value=fake), \
                mock.patch.object(main.time, "sleep", lambda _s: None), \
                mock.patch.object(main.time, "monotonic", lambda: clock[0]), self.assertRaises(Stop):
            threads[0]["target"]()
        self.assertEqual(fake.refresh.call_count, 2)    # the second refresh came, an hour after the first
        self.assertEqual(clock[0], 3600)


class SeedFollowsTest(unittest.TestCase):
    """D1 migration seeding: team follows from teams-tagged event groups, once per team (RevEngine review)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for patch in (mock.patch.object(configmod, "DATA_DIR", self.tmp.name),
                      mock.patch("app.guide.CACHE_DIR", self.tmp.name)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_seeds_once_and_never_resurrects_an_unfollowed_team(self):
        import copy as _copy
        from app.sports import index as sports_index
        from tests.test_sports_index import game as source_game

        # A one-game index: an NFL game, so the alias table files league_id "football/nfl".
        nfl = source_game("espn", "nfl1", "National Football League", "football/nfl", NOW + 2 * H,
                          ("Kansas City Chiefs", "kc1"), ("Buffalo Bills", "buf1"), country="United States")
        sports_index.refresh({}, now=NOW, sources={"espn": lambda day: [nfl] if day == "20261211" else []},
                             sleep=lambda s: None)
        league_key = sports_index.league_key_for("espn", "football/nfl")
        self.assertTrue(league_key, sports_index.tree())
        kc = next(t["key"] for t in sports_index.league(league_key)["teams"] if "Kansas City" in t["name"])

        # The provider catalog the channel's stream is read from.
        os.makedirs(os.path.join(self.tmp.name, "cache"), exist_ok=True)
        with open(os.path.join(self.tmp.name, "cache", "catalog-p1.json"), "w") as f:
            json.dump({"streams": [{"stream_id": "1", "name": "Kansas City Chiefs", "group": "NFL Teams"}],
                       "groups": ["NFL Teams"]}, f)

        cfg = {"providers": [{"id": "p1", "groups": ["NFL Teams"],
                              "event_groups": {"NFL Teams": {"kind": "teams", "league": "football/nfl"}}}],
               "channels": [{"id": 1, "name": "Kansas City Chiefs", "enabled": True,
                             "streams": [{"provider": "p1", "stream_id": "1"}],
                             "guide": {"mode": "gracenote", "station_id": "", "xmltv_id": ""}}],
               "sports": {"guide": []}}

        class Store:
            def __init__(self, c):
                self.cfg = c

            def get(self):
                return self.cfg

            def update(self, mutate):
                c = _copy.deepcopy(self.cfg)
                r = mutate(c)
                self.cfg = c
                return r

        store = Store(cfg)
        self.assertEqual(channels.seed_follows(store), 1)                       # seeded once
        self.assertEqual(store.cfg["sports"]["guide"], [{"kind": "team", "key": kc}])
        self.assertEqual(channels.seed_follows(store), 0)                       # not again
        store.cfg["sports"]["guide"] = []                                       # the user unfollows
        self.assertEqual(channels.seed_follows(store), 0)                       # never resurrected
        self.assertEqual(store.cfg["sports"]["guide"], [])
