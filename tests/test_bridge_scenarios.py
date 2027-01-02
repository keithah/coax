"""Bridge decisions through the local HTTP server and fake FastChannels."""
from concurrent.futures import ThreadPoolExecutor
import threading
import time
from types import SimpleNamespace
from unittest import mock

from app import server
from tests import test_drm_relay as relay


class BridgeScenarios(relay.RelayCase):
    limit_one = relay.StatusTests.limit_one
    bridge_choice = relay.StatusTests.bridge_choice

    def setUp(self):
        super().setUp()
        self.limit_one()
        self.mutate(lambda cfg: next(p for p in cfg["providers"] if p["id"] == "fc1")["sources"]["sling"].update(limit=2))
        self.bridge_fc()

    def test_delayed_manifest_cannot_replace_new_play_cues(self):
        ads, drm = self.app.ads, self.app.drm
        for path, target, method in (("manifest", drm, "manifest"), ("manifest", ads, "sent"),
                                     ("warp/manifest", ads, "sent")):
            with self.subTest(path=path, delay=method):
                pending, release = threading.Event(), threading.Event()
                original = getattr(target, method)

                def delayed(*args, **kwargs):
                    if not pending.is_set():
                        pending.set()
                        self.assertTrue(release.wait(5))
                    return original(*args, **kwargs)

                with mock.patch.object(server.Handler, "_warp", return_value={}), \
                        mock.patch.object(target, method, side_effect=delayed), ThreadPoolExecutor(1) as pool:
                    first = pool.submit(self.drm, "/3/fairplay/" + path)
                    try:
                        self.assertTrue(pending.wait(5))
                        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
                        (who, *_), = drm.held()
                        source = ads._sources[who]
                        source["evidence"]["marked"] = True
                        source["spans"] = [(100, 120)]
                    finally:
                        release.set()
                    self.assertEqual(first.result()[0], 302)
                self.assertIs(drm.current(who), source["play"])
                self.assertIs(ads._sources[who], source)
                self.assertTrue(source["evidence"]["marked"])
                self.assertEqual(source["spans"], [(100, 120)])

    def test_delayed_initial_claim_cannot_take_a_newer_play(self):
        ads, drm = self.app.ads, self.app.drm
        claim = server.Handler._claim
        for path in ("manifest", "warp/manifest"):
            with self.subTest(path=path):
                pending, release = threading.Event(), threading.Event()

                def delayed(*args, **kwargs):
                    if not pending.is_set():
                        pending.set()
                        self.assertTrue(release.wait(5))
                    return claim(*args, **kwargs)

                with mock.patch.object(server.Handler, "_claim", delayed), ThreadPoolExecutor(1) as pool:
                    first = pool.submit(self.drm, "/3/fairplay/" + path)
                    try:
                        self.assertTrue(pending.wait(5))
                        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
                        (who, *_), = drm.held()
                        source = ads._sources[who]
                    finally:
                        release.set()
                    self.assertEqual(first.result()[0], 409)
                self.assertIs(drm.current(who), source["play"])
                self.assertIs(ads._sources[who], source)
                self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
                self.assertIsNot(drm.current(who), source["play"])

    def test_delayed_fallback_cannot_pin_a_new_play_to_its_license(self):
        drm, fc = self.app.drm, relay.fastchannels
        with fc.state_lock("fc1"):
            state = fc.load_state("fc1")
            state["resolved"]["10"] = {k: v.replace(relay.FP, "/play/other/fairplay") if isinstance(v, str) else v
                                       for k, v in state["resolved"]["9"].items()}
            fc.save_state("fc1", state)
        self.fake.set("/play/other/fairplay/license", (200, {}, b"OTHER"))
        self.mutate(lambda cfg: next(c for c in cfg["channels"] if c["id"] == 3)["streams"].append(
            {"provider": "fc1", "stream_id": "10"}))
        for path in ("manifest", "warp/manifest"):
            with self.subTest(path=path):
                pending, release = threading.Event(), threading.Event()
                source, claim = drm.source, server.Handler._claim

                def busy(handler, row, *args):
                    if not pending.is_set() and row[1][1] == "9":
                        return False
                    return claim(handler, row, *args)

                def delayed(play, sources, starts, **kwargs):
                    if starts and sources == [("fc1", "10")]:
                        pending.set()
                        self.assertTrue(release.wait(5))
                    return source(play, sources, starts, **kwargs)

                with mock.patch.object(server.Handler, "_claim", busy), mock.patch.object(drm, "source", delayed), \
                        ThreadPoolExecutor(1) as pool:
                    first = pool.submit(self.drm, "/3/fairplay/" + path)
                    try:
                        self.assertTrue(pending.wait(5))
                        self.assertEqual(self.drm("/3/fairplay/manifest")[2], relay.CDN)
                    finally:
                        release.set()
                    self.assertEqual(first.result()[0], 409)
                self.assertEqual(next(iter(drm._sources.values()))[1], ("fc1", "9"))
                self.assertEqual(self.drm("/3/fairplay/license", relay.KEY_REQUEST)[:2], (200, b"\x00CKC\xff"))
                self.assertEqual(drm.held()[0][-1], "9")

    def test_mpd_after_license_restores_ad_state_for_the_new_hold(self):
        ads, drm = self.app.ads, self.app.drm
        marked = relay.MPD.replace(b"<Period>", b'<Period><EventStream schemeIdUri="urn:scte:35"/>')
        for initial, allowed in ((relay.MPD, True), (marked, False)):
            with self.subTest(allowed=allowed):
                relay.RelayTests.self_served(self, initial)
                location = self.drm("/3/widevine/manifest")[2]
                (who, *_), = drm.held()
                old = drm.current(who)
                old["seen"] -= relay.drmrelay.HELD_FOR
                self.assertEqual(drm.held(), [])
                self.assertEqual(self.drm("/3/widevine/license", relay.KEY_REQUEST)[0], 200)
                play = drm.current(who)
                self.assertIsNot(play, old)
                self.assertFalse(ads.prepare_handoff(who, 3, None, play)[0])
                relay.RelayTests.self_served(self, relay.MPD)
                self.assertEqual(relay.RelayTests.get(self, location)[0], 200)
                self.assertIs(ads._sources[who]["play"], play)
                self.assertEqual(ads.prepare_handoff(who, 3, None, play)[0], allowed)

    def test_marked_mpd_in_flight_when_another_request_restores_the_hold(self):
        ads, drm = self.app.ads, self.app.drm
        marked = relay.MPD.replace(b"<Period>", b'<Period><EventStream schemeIdUri="urn:scte:35"/>')
        for winner, way in (("retune", ""), ("license", ""), ("mpd", ""), ("license", "warp/")):
            with self.subTest(winner=winner, way=way), mock.patch.object(server.Handler, "_warp", return_value={}):
                relay.RelayTests.self_served(self, relay.MPD)
                location = self.drm("/3/widevine/" + way + "manifest")[2]
                self.assertFalse(next(iter(ads._sources.values()))["evidence"]["marked"])
                (who, *_), = drm.held()
                drm.current(who)["seen"] -= relay.drmrelay.HELD_FOR
                get = relay.RelayTests.get
                read = drm.manifest

                def delayed(*args, **kwargs):
                    with mock.patch.object(drm, "manifest", read):
                        if winner == "license":
                            self.assertEqual(self.drm("/3/widevine/license", relay.KEY_REQUEST)[0], 200)
                        elif winner == "mpd":
                            self.assertEqual(get(self, location)[0], 200)
                        else:
                            self.assertEqual(self.drm("/3/widevine/manifest")[0], 302)
                    return marked

                with mock.patch.object(drm, "manifest", delayed):
                    self.assertEqual(get(self, location)[0], 200)
                play = drm.current(who)
                self.assertEqual(get(self, location)[0], 200)
                self.assertIs(ads._sources[who]["play"], play)
                self.assertEqual(ads.prepare_handoff(who, 3, None, play)[0], winner == "retune")
                ads._sources.clear()  # each case starts without evidence from the previous feed

    def test_license_restores_a_missing_hold_until_a_bridge_switch(self):
        drm = self.app.drm

        def license_post():
            self.assertEqual(self.drm("/3/fairplay/license", relay.KEY_REQUEST)[:2], (200, b"\x00CKC\xff"))

        license_post()   # no manifest in memory after a restart
        (viewer, *_), = drm.held()
        play = drm.current(viewer)
        license_post()
        self.assertIs(drm.current(viewer), play)
        self.assertTrue(drm.switched(viewer, play))
        license_post()
        self.assertEqual(drm.held(), [])

    def test_missing_license_counts_a_concurrent_play_only_once(self):
        self.mutate(lambda cfg: next(p for p in cfg["providers"] if p["id"] == "fc1")["sources"]["sling"].update(limit=1))
        drm = self.app.drm
        for winner in ("manifest", "license", "other device", "bridge"):
            with self.subTest(winner=winner):
                pending, release = threading.Event(), threading.Event()
                read = server.Handler._key_request

                def delayed(handler):
                    if not pending.is_set():
                        pending.set()
                        self.assertTrue(release.wait(5))
                    return read(handler)

                with mock.patch.object(server.Handler, "_key_request", delayed), ThreadPoolExecutor(1) as pool:
                    first = pool.submit(self.drm, "/3/fairplay/license", relay.KEY_REQUEST)
                    try:
                        self.assertTrue(pending.wait(5))
                        if winner == "license":
                            self.assertEqual(self.drm("/3/fairplay/license", relay.KEY_REQUEST)[0], 200)
                        else:
                            token = self.other if winner == "other device" else True
                            self.assertEqual(self.drm("/3/fairplay/manifest", token=token)[0], 302)
                        (viewer, *_), = drm.held()
                        play = drm.current(viewer)
                        if winner == "bridge":
                            self.assertTrue(drm.switched(viewer, play))
                    finally:
                        release.set()
                    status = first.result()[0]
                if winner == "bridge":
                    self.assertEqual(drm.held(), [])
                else:
                    self.assertIs(drm.current(viewer), play)
                    self.assertEqual(len(drm.held()), 1)
                    drm.ended(play["user"], {"id": viewer[0]}, play["client_ip"], play)
                self.assertEqual(status, 409 if winner == "other device" else 200)

    def test_bridge_switch_during_license_body_read_never_reclaims_a_slot(self):
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        drm = self.app.drm
        (viewer, *_), = drm.held()
        read = server.Handler._key_request

        def switching(handler):
            self.assertTrue(drm.switched(viewer, drm.current(viewer)))
            return read(handler)

        with mock.patch.object(server.Handler, "_key_request", switching), mock.patch.object(server.Handler, "_claim") as claim:
            self.assertEqual(self.drm("/3/fairplay/license", relay.KEY_REQUEST)[0], 200)
            claim.assert_not_called()
        self.assertEqual(drm.held(), [])

    def test_clock_waits_for_one_unencoded_connection(self):
        hub = self.app.hub
        raw = SimpleNamespace(channel_id=3, bridge_viewer="tv", engine=None)
        limited = SimpleNamespace(channel_id=3, bridge_viewer="tv", engine=object())
        stream = mock.Mock()
        stream.bridge_reply.return_value = (12, False, False, None)
        with mock.patch.object(hub, "_sessions", [SimpleNamespace(share=stream)]):
            for connections in ([raw, limited], [limited, raw], [limited], [raw, SimpleNamespace(**vars(raw))]):
                stream.live = connections
                self.assertEqual(hub.bridge_time(3, "tv"), (None, False, False, None))
            stream.bridge_reply.assert_not_called()
            stream.live = [raw]
            self.assertEqual(hub.bridge_time(3, "tv"), (12, False, False, None))

    def test_three_concurrent_checks_choose_one_starter(self):
        tokens = [self.token, self.other, self.login(device_name="Tablet")[1]["token"]]
        barrier = threading.Barrier(3, timeout=5)
        choose = self.app.hub.bridge_choice

        def together(*args, **kwargs):
            barrier.wait()
            return choose(*args, **kwargs)

        with mock.patch.object(self.app.hub, "bridge_choice", side_effect=together), ThreadPoolExecutor(3) as pool:
            choices = list(pool.map(self.bridge_choice, tokens))
        self.assertCountEqual(choices, ["direct", "start", "warming"])
        self.assertEqual(len(self.app.hub._bridge_plans), 1)

    def test_starter_closes_before_first_read(self):
        tablet = self.login(device_name="Tablet")[1]["token"]
        self.assertEqual(self.bridge_choice(self.token), "direct")
        self.assertEqual(self.bridge_choice(self.other), "start")
        hub = self.app.hub
        who, = hub._bridge_plans
        viewer = hub.bridge_view("u3", who, "127.0.0.1", "test")
        self.assertIsNotNone(viewer)
        try:
            self.assertEqual(self.bridge_choice(tablet), "warming")
        finally:
            viewer.close()
        self.assertEqual(self.bridge_choice(tablet), "start")

    def test_failed_starter_releases_waiting_device(self):
        tablet = self.login(device_name="Tablet")[1]["token"]
        self.assertEqual(self.bridge_choice(self.token), "direct")
        self.assertEqual(self.bridge_choice(self.other), "start")

        def unavailable(*args, **kwargs):
            self.assertEqual(self.bridge_choice(tablet), "warming")
            return None, False

        headers = {"Authorization": "Bearer " + self.other}
        with mock.patch.object(self.app.hub, "_open", side_effect=unavailable) as opened:
            self.assertEqual(self.request("GET", "/stream/u3.ts?bridge=1", headers=headers)[0], 409)
            opened.assert_called_once()
        self.assertEqual(self.bridge_choice(tablet), "start")

    def test_failed_starter_keeps_superseding_reservation(self):
        tablet = self.login(device_name="Tablet")[1]["token"]
        self.assertEqual(self.bridge_choice(self.token), "direct")
        self.assertEqual(self.bridge_choice(self.other), "start")

        def superseded(*args, **kwargs):
            self.assertEqual(self.bridge_choice(self.other), "start")
            return None, False

        headers = {"Authorization": "Bearer " + self.other}
        with mock.patch.object(self.app.hub, "_open", side_effect=superseded) as opened:
            self.assertEqual(self.request("GET", "/stream/u3.ts?bridge=1", headers=headers)[0], 409)
            opened.assert_called_once()
        self.assertEqual(self.bridge_choice(tablet), "warming")
        self.assertEqual(len(self.app.hub._bridge_plans), 1)

    def ready_session(self):
        stream = SimpleNamespace(live=[object()], ended=False, pulled=time.monotonic(),
                                 cond=threading.Condition(), end=188, _marked=False,
                                 _pictures=SimpleNamespace(next_check=0), handoff=mock.Mock(return_value=True))
        session = SimpleNamespace(cur_key=("fc1", "9"), line_id="bridge", extra_slots=[], closed=False, had_video=True, share=stream,
                                  no_video=0, screen=None, reserve_empty=False, locking=False, switch_msg=None)
        return session

    def test_bridge_uses_the_active_failover_slot_and_rejects_reassignment(self):
        hub = self.app.hub
        session = self.ready_session()
        with mock.patch.object(hub, "_sessions", [session]):
            session.extra_slots = [("fc1", "default")]
            self.assertFalse(hub._bridges_locked(session.cur_key))
            session.line_id = "default"
            session.extra_slots = [("fc1", "bridge")]
            self.assertEqual(hub._bridges_locked(session.cur_key), [session])

            def reassign(*args):
                session.extra_slots = [("fc1", "bridge-2")]
                return True

            session.share.handoff.side_effect = reassign
            check = hub.begin_bridge_check("tv")
            self.assertFalse(hub.bridge_handoff(3, session.cur_key, "tv", 12, check=check))
            session.share.handoff.assert_called_once()

    def test_previous_owner_prevents_a_second_start_until_it_closes(self):
        hub = self.app.hub
        old = self.ready_session()
        old.line_id = "bridge-2"
        self.assertEqual(self.bridge_choice(self.token), "direct")
        with mock.patch.object(hub, "_sessions", [old]):
            self.assertEqual(self.bridge_choice(self.other), "direct")
            self.assertFalse(hub._bridge_plans)
        self.assertEqual(self.bridge_choice(self.other), "start")

    def test_bridge_scan_skips_previous_owner_of_the_same_feed(self):
        hub = self.app.hub
        old, current = self.ready_session(), self.ready_session()
        old.line_id = "bridge-2"
        with mock.patch.object(hub, "_sessions", [old, current]), \
                mock.patch.object(hub, "_bridge_owner", return_value="bridge"):
            check = hub.begin_bridge_check("tv")
            self.assertTrue(hub.bridge_handoff(3, current.cur_key, "tv", 12, check=check, provider={}))
            old.share.handoff.assert_not_called()
            current.share.handoff.assert_called_once()

    def test_plain_line_cannot_match_a_bridge_before_or_during_the_scan(self):
        hub = self.app.hub
        session = self.ready_session()
        with mock.patch.object(hub, "_sessions", [session]):
            session.line_id = "default"
            check = hub.begin_bridge_check("tv")
            self.assertFalse(hub.bridge_handoff(3, session.cur_key, "tv", 12, check=check))
            session.share.handoff.assert_not_called()
            session.line_id = "bridge-2"

            def move(*args):
                session.line_id = "default"
                return True

            session.share.handoff.side_effect = move
            self.assertFalse(hub.bridge_handoff(3, session.cur_key, "tv", 12, check=check))
            session.share.handoff.assert_called_once()
            self.assertNotIn("tv", hub._bridge_plans)

    def test_lost_bridge_during_ad_join_keeps_direct_play(self):
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        hub, drm = self.app.hub, self.app.drm
        (who, *_), = drm.held()
        play = drm.current(who)
        for loss in ("departure", "failure"):
            with self.subTest(loss=loss):
                session = self.ready_session()
                stream = session.share
                joined = mock.Mock(session=session, dropped=False, aligned_end=stream.end, aligned_buffered=False)

                def join(*args, **kwargs):
                    stream.live.append(joined)
                    if loss == "departure":
                        joined.dropped = True
                        stream.live.remove(joined)
                    else:
                        stream.ended = True
                    return joined

                with mock.patch.object(hub, "_sessions", [session]), mock.patch.object(hub, "_join", side_effect=join):
                    check = hub.begin_bridge_check(who)
                    self.assertTrue(hub.bridge_handoff(3, session.cur_key, who, 4, play, check=check))
                    stream.handoff.assert_called_once_with(check, 4)
                    headers = {"Authorization": "Bearer " + self.token}
                    self.assertEqual(self.request("GET", "/stream/u3.ts?bridge=1", headers=headers)[0], 409)
                    joined.close.assert_called_once_with()
                    self.assertIs(drm.current(who), play)
                    self.assertNotIn(who, hub._bridge_plans)

    def test_bridge_changes_while_waiting_for_playlist_guard(self):
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        hub, drm = self.app.hub, self.app.drm
        (who, *_), = drm.held()
        play = drm.current(who)
        for field, value in (("ended", True), ("_marked", True), ("pulled", 0)):
            with self.subTest(field=field), ThreadPoolExecutor(1) as pool:
                session = self.ready_session()
                stream = session.share
                joined = mock.Mock(session=session, dropped=False, aligned_end=stream.end, aligned_buffered=False)
                stream.live.append(joined)
                waiting, changed = threading.Event(), threading.Event()

                def guard(switch):
                    waiting.set()
                    self.assertTrue(changed.wait(5))
                    return switch()

                with mock.patch.object(hub, "_sessions", [session]), mock.patch.object(hub, "_join", return_value=joined):
                    check = hub.begin_bridge_check(who)
                    self.assertTrue(hub.bridge_handoff(3, session.cur_key, who, None, play, check=check, guard=guard))
                    result = pool.submit(hub.bridge_view, "u3", who, "127.0.0.1", "test", play, relay=drm)
                    self.assertTrue(waiting.wait(5))
                    with stream.cond:
                        setattr(stream, field, value)
                    changed.set()
                    self.assertIsNone(result.result(timeout=5))
                    joined.close.assert_called_once_with()
                    self.assertIs(drm.current(who), play)

    def test_recheck_bridge_conditions_after_alignment(self):
        from app import share
        from tests.test_adbreaks import picture, tables

        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        hub, drm = self.app.hub, self.app.drm
        (who, *_), = drm.held()
        play = drm.current(who)
        sei = share.adbreaks.admarks._sei
        for left, change in ((None, "bytes"), (20, "bytes"), (20, "correction"), (20, "empty")):
            with self.subTest(left=left, change=change):
                session = self.ready_session()
                session.name = "BET"
                session.hub = hub
                session.channel_id = 3
                stream = session.share = share.Share(session)
                peer = share.Viewer(session, {"id": 3}, "ip", "app")
                stream.add(peer)
                stream._keep(tables() + picture(0, more=sei("one", left) if left else b""))

                def guard(switch):
                    self.assertEqual(stream.live[-1].aligned_end, stream.end)
                    if change == "empty":
                        session.reserve_empty = True
                    elif change == "correction":
                        stream._pictures.next_check = time.monotonic() + 5
                    else:
                        stream._keep(picture(1, more=sei("two", 19)))
                    return switch()

                with mock.patch.object(hub, "_sessions", [session]):
                    check = hub.begin_bridge_check(who)
                    self.assertTrue(hub.bridge_handoff(3, session.cur_key, who, left, play, check=check, guard=guard))
                    self.assertIsNone(hub.bridge_view("u3", who, "ip", "app", play, relay=drm))
                    self.assertEqual(stream.live, [peer])
                    self.assertIs(drm.current(who), play)

    def test_unmarked_playlist_can_join_without_a_break(self):
        self.assertEqual(self.drm("/3/fairplay/manifest")[0], 302)
        hub = self.app.hub
        (who, *_), = self.app.drm.held()
        session = self.ready_session()
        body = b"#EXTM3U\n#EXT-X-TARGETDURATION:6\n#EXTINF:6,\nvideo.ts\n"
        with mock.patch.object(hub, "_sessions", [session]), \
                mock.patch.object(relay.renditions, "read", return_value=(200, body, relay.CDN, None)) as read:
            reply = self.ask("GET", "/channels/3/bridge?playing=1", self.token)[1]
            self.assertEqual(reply["bridge"], "ready")
            read.assert_called()
            session.share.handoff.assert_called_once_with(hub._bridge_checks[who], None)
