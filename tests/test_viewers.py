"""Status viewers: the host name and, for a public address, the place behind each viewer's address."""
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from app import viewers  # noqa: E402


class ViewerTests(unittest.TestCase):
    def setUp(self):
        viewers._known.clear()
        viewers._busy.clear()
        viewers._dvr.update(at=0.0, busy=False, watchers={}, maps={}, _list_maps={}, _game_rows={},
                            _game_devices=set(), maps_at=0.0, failed_at=0.0, down=False, game_error=False,
                            lineup_error=False)

    def test_describe_never_waits_and_answers_once_resolved(self):
        started = []
        self.assertEqual(viewers.describe("192.168.1.20", start=started.append), {})
        self.assertEqual(started, ["192.168.1.20"])
        # a second poll while the lookup runs starts no second lookup
        self.assertEqual(viewers.describe("192.168.1.20", start=started.append), {})
        self.assertEqual(started, ["192.168.1.20"])
        with mock.patch.object(viewers.socket, "gethostbyaddr", return_value=("appletv.lan", [], [])), \
                mock.patch.object(viewers.egress, "locate_ip") as locate:
            viewers.resolve("192.168.1.20")
        locate.assert_not_called()          # a LAN address has no place
        self.assertEqual(viewers.describe("192.168.1.20", start=started.append),
                         {"host": "appletv.lan", "location": None})
        self.assertEqual(started, ["192.168.1.20"])

    def test_dvr_watchers_are_matched_by_the_dvrs_own_numbers_and_never_waited_for(self):
        cfg = {"channels_dvr": {"url": "http://dvr"},
               "lineups": [{"id": "main", "guide": "xmltv"}, {"id": "other", "guide": "gracenote"}]}
        viewers._dvr.update(at=0.0, busy=False, watchers={}, maps={}, maps_at=0.0)
        started = []
        self.assertEqual(viewers.dvr_watchers(cfg, ["main"], start=lambda *a: started.append(a)), {})
        self.assertEqual(viewers.dvr_watchers(cfg, ["main"], start=lambda *a: started.append(a)), {})
        self.assertEqual(started, [(cfg, ["M3U-coaxmain"])])      # one read, and the poll did not wait for it
        stream = lambda dev, ch, who: {"activity": "Watching ch%s from %s (Remux Running: 5s)" % (ch, who),
                                       "tuner": {"device_id": dev, "channel": ch}}
        answers = {
            "/dvr/activity": {"streams": [stream("M3U-coaxmain", "4001", "Den"), stream("107AD491", "7.1", "Den"),
                                          stream("M3U-coaxmain", "6000", "Em House"),
                                          {"activity": "Recording ch4000", "tuner": {"device_id": "M3U-coaxmain", "channel": "4000"}}]},
            "/devices/M3U-coaxmain/channels": [{"ID": "coax-2", "GuideNumber": "4001"},
                                               {"ID": "coax-game-6000", "GuideNumber": "6000"},
                                               {"ID": "x", "GuideNumber": "9"}],
            "/dvr/clients/info": [{"hostname": "Den", "connected": True, "local_ip": "192.168.1.20", "remote_ip": "203.0.113.9",
                                   "device": "AppleTV14,1", "platform": "tvOS 27"},
                                  {"hostname": "Em House", "connected": True, "remote_ip": "24.22.93.246",
                                   "device": "AppleTV11,1", "platform": "tvOS 27"},
                                  {"hostname": "Den", "connected": False, "remote_ip": "198.51.100.1", "seen_at": 9}],
        }
        want = {2: [{"name": "Den", "ip": "192.168.1.20", "device": "AppleTV14,1", "platform": "tvOS 27"}],
                900000100: [{"name": "Em House", "ip": "24.22.93.246", "device": "AppleTV11,1", "platform": "tvOS 27"}]}
        games = mock.Mock(return_value=[{"id": "900000100", "number": "6000"}])
        with mock.patch("app.sports.channels.channels", games):
            self.assertEqual(viewers.dvr_read(cfg, ["M3U-coaxmain"], call=answers.__getitem__), want)
            self.assertEqual(viewers.dvr_watchers(cfg, ["main"], start=started.append), want)
            self.assertEqual(viewers.channel_of("M3U-coaxmain", "6000"), 900000100)
            # A new game on the same number gets its new channel id without waiting for the channel-list cache.
            games.return_value = [{"id": "900000101", "number": "6000"}]
            want_new = {2: want[2], 900000101: want[900000100]}
            self.assertEqual(viewers.dvr_read(cfg, ["M3U-coaxmain"], call=answers.__getitem__), want_new)
            self.assertEqual(viewers.channel_of("M3U-coaxmain", "6000"), 900000101)
            # A new game on a number the cached channel list did not have still maps from the live stream number.
            games.return_value = [{"id": "900000102", "number": "6001"}]
            new_stream = dict(answers["/dvr/activity"], streams=[
                stream("M3U-coaxmain", "6001", "Em House")])
            self.assertEqual(viewers.dvr_read(cfg, ["M3U-coaxmain"],
                                              call=lambda path: new_stream if path == "/dvr/activity"
                                              else answers[path]), {900000102: want[900000100]})
            # An ordinary channel already mapped on another device keeps its id even if its number is a live game.
            games.return_value = [{"id": "900000100", "number": "6000"}]
            with_other = dict(answers)
            with_other["/dvr/activity"] = dict(answers["/dvr/activity"], streams=[
                stream("M3U-coaxother", "6000", "Den")])
            with_other["/devices/M3U-coaxother/channels"] = [{"ID": "coax-3", "GuideNumber": "6000"}]
            viewers._dvr["maps_at"] = 0.0
            self.assertEqual(viewers.dvr_read(cfg, ["M3U-coaxmain", "M3U-coaxother"], call=with_other.__getitem__),
                             {3: [{"name": "Den", "ip": "192.168.1.20", "device": "AppleTV14,1", "platform": "tvOS 27"}]})
            # A live game takes its pool number from a stale ordinary row on the game-carrying source.
            stale = dict(answers)
            stale["/dvr/activity"] = dict(answers["/dvr/activity"], streams=[
                stream("M3U-coaxmain", "6000", "Em House")])
            stale["/devices/M3U-coaxmain/channels"] = [
                {"ID": "coax-2", "GuideNumber": "4001"}, {"ID": "coax-3", "GuideNumber": "6000"}]
            viewers._dvr["maps_at"] = 0.0
            self.assertEqual(viewers.dvr_read(cfg, ["M3U-coaxmain"], call=stale.__getitem__),
                             {900000100: want[900000100]})
            # Missing game row and a failing game store leave ordinary channels mapped.
            games.return_value = []
            viewers._dvr["maps_at"] = 0.0
            self.assertEqual(viewers.dvr_read(cfg, ["M3U-coaxmain"], call=answers.__getitem__), {2: want[2]})
            self.assertIsNone(viewers.channel_of("M3U-coaxmain", "6000"))
            games.side_effect = RuntimeError("store down")
            self.assertEqual(viewers.dvr_read(cfg, ["M3U-coaxmain"], call=answers.__getitem__), {2: want[2]})
        named = viewers.watchers_from([stream("M3U-coaxmain", "4001", "Living Room (2)")],
                                      [{"hostname": "Living Room", "remote_ip": "203.0.113.1"},
                                       {"hostname": "Living Room (2)", "remote_ip": "203.0.113.2"}], {"M3U-coaxmain": {"4001": 2}})
        self.assertEqual((named[2][0]["name"], named[2][0]["ip"]), ("Living Room (2)", "203.0.113.2"))
        m3u = lambda text: viewers.watchers_from(   # an M3U source's wording, as the DVR wrote it for a coax channel
            [{"activity": text, "tuner": {"device_id": "M3U-coaxmain", "channel": "4001"}}],
            [{"hostname": "Den", "remote_ip": "203.0.113.1", "device": "AppleTV14,1"}], {"M3U-coaxmain": {"4001": 2}})[2][0]
        self.assertTrue(viewers.WATCHING.match("Watching ch4001 ESPN 2 from 192.168.1.9: buf=0% drop=0%"))
        self.assertEqual(m3u("Watching ch4001 ESPN 2 from 192.168.1.9: buf=0% drop=0%")["ip"], "192.168.1.9")
        self.assertEqual(m3u("Watching ch4001 Live from LA from Den: buf=0%")["device"], "AppleTV14,1")
        self.assertEqual(m3u("Watching ch4001 ESPN 2 from 203.0.113.1: buf=0%")["name"], "Den")
        self.assertEqual(m3u("Watching ch4001 ESPN 2 from fe80::1c2: buf=0%")["ip"], "fe80::1c2")
        shared = viewers.watchers_from(
            [{"activity": "Watching ch4001 ESPN 2 from 203.0.113.7: buf=0%", "tuner": {"device_id": "d", "channel": "1"}}],
            [{"hostname": "Den", "remote_ip": "203.0.113.7"}, {"hostname": "Attic", "remote_ip": "203.0.113.7"}],
            {"d": {"1": 2}})[2][0]
        self.assertEqual((shared["name"], shared["ip"]), ("203.0.113.7", "203.0.113.7"))   # two clients share it
        dad = m3u("Watching ch4001 ESPN 2 from Dad: buf=0%")                    # an unknown player, not an address
        self.assertEqual((dad["name"], dad["ip"]), ("Dad", ""))
        self.assertEqual(m3u("Watching ch4001 Live from Den (East) from 192.168.1.9: buf=0%")["ip"], "192.168.1.9")
        viewers._dvr["at"] -= 3 * viewers.DVR_TTL                                 # Status was closed for a while
        self.assertEqual(viewers.dvr_watchers(cfg, ["main"], start=lambda *a: None), {})
        viewers._dvr.update(at=viewers.time.time() - 3 * viewers.DVR_TTL, busy=True, watchers=want)   # a slow read
        self.assertEqual(viewers.dvr_watchers(cfg, ["main"], start=started.append), want)
        viewers._dvr.update(at=viewers.time.time(), busy=False)
        self.assertEqual(viewers.dvr_read(cfg, ["M3U-coaxmain"], call=lambda path: 1 / 0), want)   # DVR down: the last reading stands
        self.assertEqual(viewers.dvr_watchers({"channels_dvr": {"url": ""}}, ["main"], start=started.append), {})

    def test_a_failed_read_backs_off_and_logs_once(self):
        """A hung DVR (Dec 12, 2026: read timeouts every poll) is asked at most once a DVR_FAIL, logged once
        per outage, and never blanks the last reading."""
        cfg = {"channels_dvr": {"url": "http://dvr"}}
        started = []
        viewers._dvr.update(watchers={"x": []}, at=0.0, busy=False)
        with self.assertLogs("coax.viewers", "INFO") as logs:
            viewers.dvr_read(cfg, ["M3U-coaxmain"], call=lambda path: 1 / 0)
        self.assertEqual(len(logs.output), 1)
        self.assertIn("trying again later", logs.output[0])
        # no new read starts until the cool-down passes, however old the reading is
        viewers._dvr["at"] = 0.0
        self.assertEqual(viewers.dvr_watchers(cfg, ["main"], start=started.append), {"x": []})
        self.assertEqual(started, [])
        # a second failure while still down logs nothing more
        viewers._dvr["failed_at"] = viewers.time.time()     # (the poll above refilled `down`; fail again)
        with self.assertNoLogs("coax.viewers", "INFO"):
            viewers.dvr_read(cfg, ["M3U-coaxmain"], call=lambda path: 1 / 0)
        # after the cool-down a read runs again, and a success clears the outage
        viewers._dvr["failed_at"] = viewers.time.time() - viewers.DVR_FAIL - 1
        viewers._dvr["at"] = 0.0                     # and the last reading is stale again
        viewers.dvr_watchers(cfg, ["main"], start=lambda *a: started.append(a))
        self.assertEqual(len(started), 1)
        self.assertEqual(viewers.dvr_read(cfg, ["M3U-coaxmain"], call=lambda path: {"streams": []}), {})
        self.assertFalse(viewers._dvr["down"])

    def test_a_public_address_gets_its_place(self):
        place = {"ip": "8.8.8.8", "city": "Mountain View", "region": "California", "country": "US", "org": "AS15169"}
        with mock.patch.object(viewers.socket, "gethostbyaddr", return_value=("dns.google", [], [])), \
                mock.patch.object(viewers.egress, "locate_ip", return_value=place):
            got = viewers.resolve("8.8.8.8")
        self.assertEqual(got, {"host": "dns.google",
                               "location": {"city": "Mountain View", "region": "California", "country": "US",
                                            "org": "AS15169"}})

    def test_failed_lookups_leave_blanks_and_free_the_address(self):
        with mock.patch.object(viewers.socket, "gethostbyaddr", side_effect=OSError("no PTR")), \
                mock.patch.object(viewers.egress, "locate_ip", return_value=None):
            got = viewers.resolve("8.8.4.4")
        self.assertEqual(got, {"host": None, "location": None})
        self.assertNotIn("8.8.4.4", viewers._busy)

    def test_a_mapped_ipv6_address_is_read_as_ipv4(self):
        with mock.patch.object(viewers.socket, "gethostbyaddr", side_effect=OSError), \
                mock.patch.object(viewers.egress, "locate_ip", return_value={"city": "X", "country": "US"}) as locate:
            viewers.resolve("::ffff:8.8.8.8")
        locate.assert_called_once_with("8.8.8.8")

    def test_no_address_is_no_lookup(self):
        started = []
        self.assertEqual(viewers.describe("", start=started.append), {})
        self.assertEqual(viewers.describe(None, start=started.append), {})
        self.assertEqual(started, [])


if __name__ == "__main__":
    unittest.main()
