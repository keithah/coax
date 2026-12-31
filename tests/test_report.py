"""The GitHub issue report names FastChannels and HDHomeRun, and nothing that says which IPTV service is used."""
import time
import unittest

from app import report

CFG = {"providers": [
    {"id": "p1", "name": "Raccoon TV", "type": "xtream", "server": "http://panel.raccoon.example:8080",
     "lines": [{"name": "kitchen", "username": "rc_user", "password": "hunter2secret"}]},
    {"id": "p2", "name": "Cats", "type": "m3u", "m3u_url": "https://lists.cats.example/get.php", "lines": []},
    {"id": "p3", "name": "My FC", "type": "fastchannels", "server": "http://192.168.1.20:5523", "lines": []},
    {"id": "p4", "name": "Attic", "type": "hdhomerun", "server": "http://192.168.1.30", "lines": []},
], "xmltv_sources": [{"id": "x1", "name": "Pigeon Listings", "url": "http://guide.pigeon.example/x.xml"}],
    "lineups": [{"id": "main", "name": "Main"}, {"id": "two", "name": "Raccoon upstairs"}]}


class ReportScrubTest(unittest.TestCase):
    def test_repeated_token_prefixes_do_not_hide_a_signed_token(self):
        text = "eyJ-" * 20000
        self.assertEqual(report._JWT.sub("********", text), text)
        self.assertEqual(report.scrubber({})("sent prefix-eyJabc.payload.signature"), "sent prefix-********")

    def test_full_secret_is_scrubbed_before_its_token_suffix(self):
        password = "sample-prefix-eyJabc.payload.signature"
        scrub = report.scrubber({"providers": [{"lines": [{"password": password}]}]})
        self.assertEqual(scrub("login " + password), "login ********")

    def test_nothing_names_the_service(self):
        scrub = report.scrubber(CFG, ["keith"])
        text = "\n".join(scrub(line) for line in [
            "provider Raccoon TV added by keith; line kitchen (rc_user / hunter2secret)",
            "GET http://panel.raccoon.example:8080/live/rc_user/hunter2secret/5.m3u8 failed",
            "Failed to resolve hostname edge7.unknown-cdn.xyz: No address",
            "HTTPConnectionPool(host='cdn.other-service.tv', port=80): requests.exceptions.ConnectionError",
            "connect to 203.0.113.9:80 and 2001:db8::1 refused, mail admin@service.example",
            "raccoon tv| panel.raccoon.example LISTS.CATS.EXAMPLE",
        ])
        for secret in ("Raccoon", "raccoon", "rc_user", "hunter2", "kitchen", "keith", "unknown-cdn", "other-service",
                       "203.0.113.9", "2001:db8", "admin@", "cats.example", "CATS.EXAMPLE"):
            self.assertNotIn(secret, text)
        self.assertIn("requests.exceptions.ConnectionError", text)

    def test_a_device_is_not_named(self):
        for end in ("", ": license: FastChannels answered HTTP 403"):
            for step in ("ready", "failed"):
                line = "[News] fairplay license %s for 192.168.1.9 (%%s)%s" % (step, end)
                for name in ("Sam's (old) phone", "Den, TV", "Den password=********"):
                    self.assertEqual(report.scrubber(CFG)(line % (name + ", tv")), "[News] fairplay license %s for <ip> (tv)%s" % (step, end))
                self.assertEqual(report.scrubber(CFG)(line % "Kodi/21.2 (Linux)"), "[News] fairplay license %s for <ip> (Kodi/21.2 (Linux))%s" % (step, end))

    def test_header_cookie_and_key_values_are_removed(self):
        scrub = report.scrubber({})
        for line in ("Authorization: Bearer SECRET1", "authorization=Basic SECRET1", "{'Authorization': 'Bearer SECRET1'}",
                     "common_headers=Authorization=Bearer%20SECRET1&User-Agent=x", "cookie: session=SECRET1; a=SECRET1",
                     "Set-Cookie: id=SECRET1", "x-api-key=SECRET1", "X-Plex-Token: SECRET1", '"access_token": "SECRET1"',
                     "license_key = https://k.example/l?token=a|Authorization=Bearer SECRET1|R{SSM}|",
                     "password: SECRET1", "header Bearer SECRET1", "playing https://c.example/x.m3u8|Authorization=Bearer SECRET1",
                     "url https://c.example/x?token=a|Cookie=a=b; sid=SECRET1", '{"session_id": "SECRET1"}', "session: SECRET1",
                     "sessionid=SECRET1", "client_secret=SECRET1", '"apikey": "SECRET1"', "q?headers=X-Api-Key%3A%20SECRET1",
                     "token%3DSECRET1", "Cookie%3A%20id%3DSECRET1", r'{\"access_token\": \"SECRET1\"}',
                     "auth=SECRET1", "sig=SECRET1&signature=SECRET1", "hdnts=exp=1~acl=/*~hmac=SECRET1", "kid=SECRET1 key=SECRET1",
                     "drm_key=SECRET1", "access_key=SECRET1", "aes_key: SECRET1", "url_sig=SECRET1",
                     "jwt: SECRET1", "sent eyJSECRET1.eyJzdWIi.SECRET1-_x to the player"):
            self.assertNotIn("SECRET1", scrub(line + "\nnext line stays"), line)
            self.assertTrue(scrub(line + "\nnext line stays").endswith("\nnext line stays"), line)
        for line in ("The token was refused, asking again", "[News] wrong password, HTTP 401", "session 3 ended", "KeyError: 'x'",
                     "no key for this channel", "authority: none", "monkey: none"):
            self.assertEqual(scrub(line), line)
        self.assertEqual(scrub("Quick Connect token: HTTP 500 from the server"), "Quick Connect token: ******** 500 from the server")
        self.assertEqual(scrub("password=******** HTTP 401"), "password=******** HTTP 401")

    def test_device_name_is_removed_from_every_viewer_line(self):
        scrub = report.scrubber({})
        for line in ("[Bravo] widevine license ready for 10.0.0.5 (Grandma Jo's Fire Stick, app)",
                     "[Bravo] fairplay license failed for 10.0.0.5 (Grandma Jo's Fire Stick, tv): HTTP 403",
                     "[Bravo] FairPlay fallback to ts for 10.0.0.5 (Grandma Jo's Fire Stick, tv): direct timeout",
                     "[Bravo] the player gave up for 10.0.0.5 (Grandma Jo's Fire Stick, app): err"):
            self.assertNotIn("Grandma", scrub(line), line)

    def test_a_long_line_is_cleaned_soon(self):
        started = time.monotonic()
        report.scrubber(CFG)("ready for x (" * 40000)
        self.assertLess(time.monotonic() - started, 5)

    def test_ordinary_log_text_survives(self):
        scrub = report.scrubber(CFG)
        for line in ("2026-12-26T10:11:12.345 audio: sound is back after about 4s",
                     "coax.hub: transcoding with h264_vaapi, AC-3 5.1 640k in hlsloop.py; index.m3u8 v1.2.5"):
            self.assertEqual(scrub(line), line)

    def test_guide_sources_and_lineup_names(self):
        text = report.scrubber(CFG)("Pigeon Listings at guide.pigeon.example; lineup Raccoon upstairs; Raccoon HD")
        for secret in ("Pigeon", "pigeon", "Raccoon"):
            self.assertNotIn(secret, text)

    def test_variants_old_names_hosts_and_paths(self):
        cfg = {"providers": [{"id": "p1", "name": "Acme TV", "type": "xtream", "server": "http://a.example",
                              "lines": [{"name": "one", "server": "alt.cdnhost.so:8080"}]}],
               "lineups": [{"id": "best-streams", "name": "Best Streams"}]}
        scrub = report.scrubber(cfg)
        for text, secret in (
                ("acme down; AcmeTV; Acme-TV; ACME_TV", "acme"),
                ("source coaxbeststreams for lineup best-streams", "beststreams"), ("lineup best-streams", "best-"),
                ("app.cdnhost.tv coax.cdnhost.net edge.cdnhost.so cdnhost.md", "cdnhost"),
                ("Edge.CdnHost.Tv cdn-host.Live GET //cdn9.cdnhost.tv/a", "cdn"),
                ("Max retries exceeded with url: /ab12cd34/ef56gh78/123.ts (Caused by", "ab12cd34"),
                ("open /ab12cd34/ef56gh78/123.m3u8 failed", "ef56gh78"),
                ("connect to alt.cdnhost.so:8080 failed", "cdnhost"),
                ("refused by 203.0.113.9. Trying 203.0.113.9...", "203.0"),
                ("2a02:1234:5678:9abc:def0:1234:5678:9abc: refused", "2a02")):
            self.assertNotIn(secret, scrub(text).lower(), text)
        for text, secret in (
                ("connect cdn9.host.tv/ab12cd34/ef56/1.ts", "ab12cd34"), ("GET //cdn9.host.tv/ab12cd34/1.ts", "ab12cd34"),
                ("cdn9.host.tv:8080/ab12cd34/ef56/1.ts", "ab12cd34"), ("app.cdnhost.ru host='coax.cdnhost.ws'", "cdnhost"),
                ("No lineups for USA 10001: none", "10001"), ("[2001:db8::1]:80/ab12cd34/1.ts", "ab12cd34")):
            self.assertNotIn(secret, scrub(text), text)
        for text in ("coax.sports.index coax.providers.hdhomerun coax.recordings",):
            self.assertEqual(scrub(text), text)
        for text in ("ssl.SSLError: urllib.error.URLError builtins.OSError socket.Timeout", "urllib3.connection.HTTPConnection object", "at 10:11:12: ok"):
            self.assertEqual(scrub(text), text)

    def test_a_renamed_provider_stays_hidden(self):
        self.addCleanup(lambda: [past.clear() for past in report._PAST])
        report.remember({"providers": [{"id": "p1", "name": "Gone Name", "type": "xtream"}]})
        text = report.scrubber({"providers": []})("[CNN HD] Blocked stream 1 (Gone Name) for 12 hours")
        self.assertNotIn("Gone", text)
        self.assertIn("CNN HD", text)

    def test_a_host_in_odd_capitals_is_still_hidden(self):
        scrub = report.scrubber({})
        self.assertEqual(scrub("redirect to cdn.other-service.cOm"), "redirect to <host>")
        self.assertEqual(scrub("requests.exceptions.ConnectionError"), "requests.exceptions.ConnectionError")

    def test_long_token_is_quick(self):
        start = time.monotonic()
        for text in ("a" * 200000, " /a" + "/." * 20000, "-/" * 20000, "refresh of " * 10000, "provider " * 10000):
            report.scrubber(CFG)(text)
        self.assertLess(time.monotonic() - start, 5)

    def test_a_lineups_ordinary_words_survive(self):
        scrub = report.scrubber({"lineups": [{"id": "main", "name": "Living Room"}]})
        self.assertEqual(scrub("on living room TV, in the room"), "on <private> TV, in the room")

    def test_coaxs_own_name_is_never_masked(self):
        line = {"name": "coax", "username": "coax", "password": "coax"}
        scrub = report.scrubber({"providers": [{"name": "Coax", "type": "xtream", "lines": [line]}],
                                 "lineups": [{"id": "coax", "name": "coax"}]}, ["Coax"])
        self.assertEqual(scrub("coax.hub: M3U-coax ch 5"), "coax.hub: M3U-coax ch 5")
        text = scrub("password=coax then http://panel.raccoon.example/live/coax/coax/5.ts")
        self.assertEqual(text, "password=******** then http://<address>")

    def test_providers_line(self):
        self.assertEqual(report.providers_line(CFG), "FastChannels, HDHomeRun, IPTV x2 (not named)")


if __name__ == "__main__":
    unittest.main()
