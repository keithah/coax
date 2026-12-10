"""Connect to Plex: the PIN sign-in against a fake plex.tv, then claiming, naming and furnishing a fake sidecar, and
the two /api/plex/connect routes. No real server is reached."""

import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ.setdefault("PLEX", "1")   # these tests run with Plex on (PlexOffTests switch it off)
from app.plexserver import connect
from tests.test_server_api import ApiTestCase

USER_TOKEN = "user-token-SECRET"
SIDECAR_TOKEN = "sidecar-token-SECRET"


class FakePlex(BaseHTTPRequestHandler):
    """plex.tv (pins, claim codes) and the identity sidecar (identity, claim, prefs, sections) on one port."""

    def log_message(self, *args):
        pass

    def _reply(self, status, body=b"", ctype="application/json"):
        body = json.dumps(body).encode() if isinstance(body, (dict, list)) else (body.encode() if isinstance(body, str) else body)
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _route(self, method):
        state = self.server.state
        parsed = urllib.parse.urlsplit(self.path)
        query = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
        token = self.headers.get("X-Plex-Token") or ""
        if token == SIDECAR_TOKEN:
            state["sidecar_calls"].append((method, parsed.path))
        state["calls"].append((method, parsed.path, query, token == USER_TOKEN,
                               self.headers.get("X-Plex-Client-Identifier")))
        if method == "POST" and parsed.path == "/api/v2/pins":
            return self._reply(201, {"id": 4242, "code": "pin-code"})
        if method == "GET" and parsed.path == "/api/v2/pins/4242":
            return self._reply(200, {"id": 4242, "code": "pin-code", "authToken": state["auth"]})
        if method == "GET" and parsed.path == "/api/v2/pins/999":
            return self._reply(404, {})
        if method == "GET" and parsed.path == "/api/claim/token.json":
            if token != USER_TOKEN:
                return self._reply(401, {})
            return self._reply(200, {"token": "claim-code"})
        if method == "GET" and parsed.path == "/identity":
            return self._reply(200, '<MediaContainer claimed="%d" machineIdentifier="m1"/>' % state["claimed"],
                               "text/xml")
        if method == "POST" and parsed.path == "/myplex/claim":
            if not state["lan_ok"]:
                return self._reply(401, "<html>Unauthorized</html>", "text/html")
            if query.get("token") == "claim-code":
                state["claimed"] = 1
                return self._reply(200, "<MediaContainer/>", "text/xml")
            return self._reply(400, "bad code", "text/plain")
        if method == "PUT" and parsed.path == "/:/prefs":
            if token not in (USER_TOKEN, SIDECAR_TOKEN):
                return self._reply(401, "")
            if "customConnections" in query:
                state["connections"] = query["customConnections"]
            if "FriendlyName" in query:
                state["name"] = query["FriendlyName"]
            if "allowedNetworks" in query:
                state["allowed"] = query["allowedNetworks"]
            return self._reply(200, "", "text/plain")
        if method == "GET" and parsed.path == "/devices.xml":
            if token != SIDECAR_TOKEN:
                return self._reply(401, "")
            rows = "".join('<Device id="%s" clientIdentifier="%s" name="x"/>' % d for d in state["devices"])
            return self._reply(200, "<MediaContainer>%s</MediaContainer>" % rows, "text/xml")
        if method == "DELETE" and parsed.path.startswith("/devices/"):
            if token != SIDECAR_TOKEN:
                return self._reply(401, "")
            gone = parsed.path[len("/devices/"):-len(".xml")]
            state["devices"] = [d for d in state["devices"] if d[0] != gone]
            return self._reply(200, "", "text/plain")
        if parsed.path == "/library/sections":
            if token != USER_TOKEN:
                return self._reply(401, "")
            if method == "GET":
                dirs = "".join('<Directory key="%d" title="%s" type="%s"/>' % (n + 1, s["name"], s["type"])
                               for n, s in enumerate(state["sections"]))
                return self._reply(200, "<MediaContainer>%s</MediaContainer>" % dirs, "text/xml")
            state["sections"].append(query)
            return self._reply(201, "<MediaContainer/>", "text/xml")
        return self._reply(404, {})

    def do_GET(self):
        self._route("GET")

    def do_POST(self):
        self._route("POST")

    def do_PUT(self):
        self._route("PUT")

    def do_DELETE(self):
        self._route("DELETE")


class FakeServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), FakePlex)
        self.state = {"auth": None, "claimed": 0, "lan_ok": True, "name": None, "sections": [], "calls": [],
                      "sidecar_calls": [], "connections": None, "devices": [("77", "m1"), ("78", "other")]}
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self):
        return "http://127.0.0.1:%d" % self.server_address[1]


class ConnectTest(unittest.TestCase):
    def setUp(self):
        self.data = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.data, True)
        self.fake = FakeServer()
        self.addCleanup(self.fake.server_close)
        self.addCleanup(self.fake.shutdown)
        self.settings = {"identity_url": self.fake.url, "identity_dir": os.path.join(self.data, "identity")}
        self.done = []
        self.connector = connect.Connector(lambda: self.settings, self.data, plex_tv=self.fake.url,
                                           on_done=lambda: self.done.append(1), sleep=lambda s: None)

    def test_client_id_is_made_once_and_kept(self):
        first = connect.client_id(self.data)
        self.assertTrue(first.startswith("coax-"))
        self.assertEqual(connect.client_id(self.data), first)
        with open(os.path.join(self.data, "cache", "plex-client-id")) as handle:
            self.assertEqual(handle.read().strip(), first)

    def test_sign_in_claims_names_and_creates_the_control_libraries(self):
        pin = self.connector.start()
        self.assertEqual(pin["pin_id"], "4242")
        auth = urllib.parse.urlsplit(pin["auth_url"])
        self.assertEqual(auth.netloc, "app.plex.tv")
        fragment = dict(urllib.parse.parse_qsl(auth.fragment.lstrip("?")))
        self.assertEqual(fragment, {"clientID": connect.client_id(self.data), "code": "pin-code",
                                    "context[device][product]": "coax"})
        self.assertEqual(self.connector.poll("4242")["state"], "waiting")
        self.fake.state["auth"] = USER_TOKEN
        with self.assertLogs("coax.plex", "INFO") as logs:
            result = self.connector.poll("4242")
        self.assertEqual(result["state"], "done", result)
        self.assertIn("claimed", result["message"])
        self.assertEqual(self.fake.state["claimed"], 1)
        self.assertEqual(self.fake.state["name"], "Coax")
        self.assertEqual(self.fake.state.get("allowed"), "")   # no one gets in without a token
        self.assertEqual([(s["name"], s["type"], s["agent"], s["scanner"], s["location"])
                          for s in self.fake.state["sections"]],
                         [("Coax Movies", "movie", "tv.plex.agents.movie", "Plex Movie", "/control-media/movies"),
                          ("Coax TV Shows", "show", "tv.plex.agents.series", "Plex TV Series", "/control-media/tv")])
        self.assertEqual(self.done, [1])
        # the user's token went only to plex.tv's claim code and the sidecar's prefs and sections
        with_token = sorted({(m, p) for m, p, _q, has, _c in self.fake.state["calls"] if has})
        self.assertEqual(with_token, [("GET", "/api/claim/token.json"), ("GET", "/library/sections"),
                                      ("POST", "/library/sections"), ("PUT", "/:/prefs")])
        self.assertTrue(all(c[4] == connect.client_id(self.data) for c in self.fake.state["calls"]))
        self.assertNotIn(USER_TOKEN, json.dumps(result) + "\n".join(logs.output))
        self.assertNotIn(USER_TOKEN, json.dumps(self.connector._pins))
        self.assertEqual(self.connector.poll("4242"), result)   # answered again without redoing anything

    def test_an_already_claimed_sidecar_only_gets_its_name_and_missing_library(self):
        self.fake.state["claimed"] = 1
        self.fake.state["sections"].append({"name": "Coax Movies", "type": "movie"})
        self.connector.start()
        self.fake.state["auth"] = USER_TOKEN
        result = self.connector.poll("4242")
        self.assertEqual(result["state"], "done", result)
        self.assertNotIn("claimed", result["message"])
        self.assertEqual([s["name"] for s in self.fake.state["sections"]], ["Coax Movies", "Coax TV Shows"])
        self.assertFalse(any(p == "/myplex/claim" for _m, p, _q, _h, _c in self.fake.state["calls"]))
        self.assertEqual(self.fake.state["name"], "Coax")

    def test_a_sidecar_that_refuses_coax_says_how_to_fix_it(self):
        self.fake.state["lan_ok"] = False
        self.connector.start()
        self.fake.state["auth"] = USER_TOKEN
        result = self.connector.poll("4242")
        self.assertEqual(result["state"], "error")
        self.assertIn("ALLOWED_NETWORKS", result["message"])
        # a real sidecar (Plex Media Server 1.43) refused with them set: the claim at its start is what is left
        self.assertIn("PLEX_CLAIM", result["message"])
        self.assertEqual(self.done, [])

    def test_unknown_or_expired_pins_and_a_missing_sidecar_address(self):
        self.assertEqual(self.connector.poll("1")["state"], "error")
        self.connector._pins["999"] = {"created": 1e18, "state": "waiting", "message": "", "busy": False}
        self.assertIn("expired", self.connector.poll("999")["message"])
        self.settings["identity_url"] = ""
        self.connector.start()
        self.fake.state["auth"] = USER_TOKEN
        self.assertIn("identity URL", self.connector.poll("4242")["message"])

    def _sidecar_prefs(self, token=SIDECAR_TOKEN):
        """The sidecar's Preferences.xml in the identity folder, as a claimed Plex writes it."""
        os.makedirs(self.settings["identity_dir"], exist_ok=True)
        with open(os.path.join(self.settings["identity_dir"], "Preferences.xml"), "w") as handle:
            handle.write('<Preferences ProcessedMachineIdentifier="m1" FriendlyName="Coax" PlexOnlineToken="%s"/>'
                         % token)

    def test_disconnect_deletes_only_coax_from_the_account_with_the_sidecars_token(self):
        self._sidecar_prefs()
        gone = []
        self.connector.on_disconnect = lambda: gone.append(1)
        with self.assertLogs("coax.plex", "INFO") as logs:
            message = self.connector.disconnect()
        self.assertIn("Disconnected", message)
        self.assertEqual(self.fake.state["devices"], [("78", "other")])
        self.assertEqual(self.fake.state["sidecar_calls"], [("GET", "/devices.xml"), ("DELETE", "/devices/77.xml")])
        self.assertEqual(connect.disconnected_machine(self.data), "m1")
        self.assertEqual(gone, [1])
        self.assertNotIn(SIDECAR_TOKEN, message + "\n".join(logs.output))
        # a second press changes nothing on plex.tv
        self.assertEqual(self.connector.disconnect(), "Coax is not connected to Plex.")
        self.assertEqual(len(self.fake.state["sidecar_calls"]), 2)

    def test_a_sidecar_only_put_aside_is_still_taken_out_of_the_account_by_a_later_disconnect(self):
        # Disconnect with the Plex server off could not reach plex.tv: Coax is still listed there
        self._sidecar_prefs()
        connect.mark_disconnected(self.data, "m1", listed=True)
        self.assertTrue(connect.is_disconnected(self.data, "m1"))
        self.assertIn("left your Plex account", self.connector.disconnect())
        self.assertEqual(self.fake.state["devices"], [("78", "other")])
        self.assertEqual(connect.disconnected_machine(self.data), "m1")
        self.assertEqual(self.connector.disconnect(), "Coax is not connected to Plex.")
        self.assertEqual(len(self.fake.state["sidecar_calls"]), 2)

    def test_disconnect_when_plex_tv_no_longer_lists_coax(self):
        self._sidecar_prefs()
        self.fake.state["devices"] = [("78", "other")]
        self.assertIn("no longer", self.connector.disconnect())
        self.assertEqual(self.fake.state["devices"], [("78", "other")])
        self.assertEqual(connect.disconnected_machine(self.data), "m1")

    def test_disconnect_without_a_sidecar_identity_fails_clearly(self):
        with self.assertRaises(connect.ConnectError) as caught:
            self.connector.disconnect()
        self.assertIn("Preferences.xml", str(caught.exception))
        self.assertEqual(self.fake.state["sidecar_calls"], [])

    def test_connect_after_disconnect_claims_again_and_sets_the_address(self):
        self._sidecar_prefs()
        self.connector.disconnect()
        self.fake.state["claimed"] = 1   # the sidecar still thinks it is claimed
        self.connector.get_config = lambda: {"server": {"base_url": "http://192.168.1.50:7780"},
                                             "plex": {"port": 32499}}
        self.connector.start()
        self.fake.state["auth"] = USER_TOKEN
        result = self.connector.poll("4242")
        self.assertEqual(result["state"], "done", result)
        self.assertIn("claimed", result["message"])
        self.assertTrue(any(p == "/myplex/claim" for _m, p, _q, _h, _c in self.fake.state["calls"]))
        self.assertEqual(self.fake.state["connections"], "http://192.168.1.50:32499")
        self.assertEqual(connect.disconnected_machine(self.data), "")

    def test_connect_after_disconnect_uses_a_sidecar_that_was_claimed_again_at_its_start(self):
        # Seen with a real sidecar (Plex Media Server 1.43): it refused coax's claim after a Disconnect, so it
        # was claimed with PLEX_CLAIM as the README says. It is in the account again: nothing is left to claim,
        # and a claim would be refused again.
        self._sidecar_prefs()
        self.connector.disconnect()
        self.fake.state["devices"].append(("79", "m1"))     # the claim at its start listed it again
        self.fake.state["claimed"] = 1
        self.fake.state["lan_ok"] = False
        self.connector.start()
        self.fake.state["auth"] = USER_TOKEN
        result = self.connector.poll("4242")
        self.assertEqual(result["state"], "done", result)
        self.assertFalse(any(p == "/myplex/claim" for _m, p, _q, _h, _c in self.fake.state["calls"]))
        self.assertEqual(connect.disconnected_machine(self.data), "")

    def test_connect_after_a_sidecar_was_only_put_aside_uses_it_again_without_a_second_claim(self):
        # it never left the account: a claim of a claimed server could be refused, and the marker would stay
        self._sidecar_prefs()
        connect.mark_disconnected(self.data, "m1", listed=True)
        self.fake.state["claimed"] = 1
        self.connector.start()
        self.fake.state["auth"] = USER_TOKEN
        result = self.connector.poll("4242")
        self.assertEqual(result["state"], "done", result)
        self.assertFalse(any(p == "/myplex/claim" for _m, p, _q, _h, _c in self.fake.state["calls"]))
        self.assertEqual(connect.disconnected_machine(self.data), "")

    def test_connect_after_a_put_aside_sidecar_was_removed_in_the_account_claims_it_again(self):
        self._sidecar_prefs()
        self.fake.state["devices"] = [("78", "other")]      # removed by hand on plex.tv
        connect.mark_disconnected(self.data, "m1", listed=True)
        self.fake.state["claimed"] = 1   # the sidecar still thinks it is claimed
        self.connector.start()
        self.fake.state["auth"] = USER_TOKEN
        result = self.connector.poll("4242")
        self.assertEqual(result["state"], "done", result)
        self.assertTrue(any(p == "/myplex/claim" for _m, p, _q, _h, _c in self.fake.state["calls"]))
        self.assertEqual(connect.disconnected_machine(self.data), "")

    def test_a_sidecar_put_aside_and_then_removed_by_hand_is_no_longer_called_listed(self):
        # plex.tv refuses the token of a device that was removed there
        self._sidecar_prefs(token="revoked-token")
        connect.mark_disconnected(self.data, "m1", listed=True)
        self.assertIn("no longer", self.connector.disconnect())
        self.assertFalse(connect.still_listed(self.data))
        self.assertEqual(self.connector.disconnect(), "Coax is not connected to Plex.")

    def test_a_sidecar_in_use_that_was_removed_in_the_account_by_hand_can_be_disconnected(self):
        # its token is refused from then on: without this every Disconnect failed and the guide kept the dead token
        self._sidecar_prefs(token="revoked-token")
        self.assertIn("no longer", self.connector.disconnect())
        self.assertEqual(connect.disconnected_machine(self.data), "m1")
        self.assertFalse(connect.still_listed(self.data))

    def test_advertise_uses_the_sidecars_own_token(self):
        self._sidecar_prefs()
        self.connector.advertise("http://coax.lan:32499")
        self.assertEqual(self.fake.state["connections"], "http://coax.lan:32499")
        self.assertEqual(self.fake.state["sidecar_calls"], [("PUT", "/:/prefs")])
        self._sidecar_prefs(token="")
        with self.assertRaises(connect.ConnectError):
            self.connector.advertise("http://coax.lan:32499")


class AdvertisedTest(unittest.TestCase):
    def address(self, base, port=None):
        plex = {} if port is None else {"port": port}
        return connect.advertised({"server": {"base_url": base}, "plex": plex})

    def test_host_of_base_url_and_the_plex_port(self):
        self.assertEqual(self.address("http://192.168.1.50:7780/", 32500),
                         {"host": "192.168.1.50", "port": 32500, "url": "http://192.168.1.50:32500", "warning": ""})
        self.assertEqual(self.address("https://coax.home.arpa")["url"], "http://coax.home.arpa:32499")
        self.assertEqual(self.address("http://[fd00::5]:7780")["url"], "http://[fd00::5]:32499")
        self.assertEqual(self.address("http://10.0.0.2:7780", "bad")["port"], 32499)

    def test_warnings_for_an_empty_or_local_base_url(self):
        empty = self.address("")
        self.assertEqual(empty["url"], "")
        self.assertIn("Base URL", empty["warning"])
        for base in ("http://localhost:7780", "http://127.0.0.1:7780", "http://[::1]:7780"):
            got = self.address(base)
            self.assertTrue(got["url"], base)
            self.assertIn("LAN address", got["warning"], base)
        self.assertEqual(connect.advertised(None)["port"], 32499)


class FakeService:
    def __init__(self, connector):
        self.connector = connector

    def status(self):
        return {"enabled": True}


class ConnectApiTest(ApiTestCase):
    """The two /api/plex/connect routes are the one Plex sign-in (app.guide.plexaccount): kept for the guide, and
    setting up the Plex server when there is one."""

    def setUp(self):
        super().setUp()
        from unittest import mock
        from app import guide
        from app import server as servermod
        cache = os.path.join(self.dir, "cache")
        os.makedirs(cache, exist_ok=True)
        for patch in (mock.patch.object(guide, "CACHE_DIR", cache),
                      mock.patch.object(servermod.configmod, "plex_available", lambda: True),
                      mock.patch.object(servermod, "wake_scheduler")):
            patch.start()
            self.addCleanup(patch.stop)
        self.fake = FakeServer()
        self.addCleanup(self.fake.server_close)
        self.addCleanup(self.fake.shutdown)
        from app.guide import plexaccount
        self.app._plex_account = plexaccount.Account(self.dir, plex_tv=self.fake.url, setup=self.app._plex_setup)

    def with_server(self):
        settings = {"identity_url": self.fake.url, "identity_dir": self.dir}
        self.app.plex = FakeService(connect.Connector(lambda: settings, self.dir, plex_tv=self.fake.url))

    def sign_in(self):
        status, body, _ = self.request("POST", "/api/plex/connect")
        self.assertEqual(status, 200, body)
        self.assertEqual(body["pin_id"], "4242")
        status, body, _ = self.request("GET", "/api/plex/connect/4242")
        self.assertEqual((status, body["state"]), (200, "waiting"))
        self.fake.state["auth"] = USER_TOKEN
        status, body, _ = self.request("GET", "/api/plex/connect/4242")
        self.assertEqual((status, body["state"]), (200, "done"), body)
        return body

    def test_routes(self):
        from app.guide import plexguide
        self.with_server()
        body = self.sign_in()
        self.assertTrue(self.fake.state["claimed"])                 # the same sign-in set up the server
        self.assertEqual(plexguide.account_token(), USER_TOKEN)      # and is kept for the guide
        self.assertNotIn(USER_TOKEN, body["message"])

    def test_routes_without_a_plex_server(self):
        from app.guide import plexguide
        self.app.plex = None
        body = self.sign_in()
        self.assertIn("Signed in", body["message"])
        self.assertFalse(self.fake.state["claimed"])
        self.assertEqual(plexguide.account_token(), USER_TOKEN)
        status, body, _ = self.request("POST", "/api/plex/disconnect")
        self.assertEqual(status, 200, body)
        self.assertEqual(plexguide.account_token(), "")
        self.assertEqual(self.request("POST", "/api/plex/disconnect")[0], 409)      # nothing to disconnect

    def test_disconnect_route(self):
        from app.guide import plexguide
        self.with_server()
        status, body, _ = self.request("POST", "/api/plex/disconnect")
        self.assertEqual(status, 502, body)   # no sidecar identity yet, and no sign-in
        plexguide.save_account(USER_TOKEN)
        with open(os.path.join(self.dir, "Preferences.xml"), "w") as handle:
            handle.write('<Preferences ProcessedMachineIdentifier="m1" PlexOnlineToken="%s"/>' % SIDECAR_TOKEN)
        status, body, _ = self.request("POST", "/api/plex/disconnect")
        self.assertEqual(status, 200, body)
        self.assertIn("Disconnected", body["message"])
        self.assertEqual(self.fake.state["devices"], [("78", "other")])
        self.assertEqual(plexguide.account_token(), "")              # the sign-in goes with it

    def test_a_sign_in_without_a_sidecar_identity_can_still_be_disconnected(self):
        from app.guide import plexguide
        self.with_server()
        plexguide.save_account(USER_TOKEN)
        status, body, _ = self.request("POST", "/api/plex/disconnect")
        self.assertEqual(status, 200, body)
        self.assertEqual(plexguide.account_token(), "")

    def sidecar_identity(self):
        """A claimed sidecar's identity on disk, where the config says it is."""
        with open(os.path.join(self.dir, "Preferences.xml"), "w") as handle:
            handle.write('<Preferences ProcessedMachineIdentifier="m1" PlexOnlineToken="%s"/>' % SIDECAR_TOKEN)
        self.app.store.update(lambda cfg: cfg["plex"].update(identity_dir=self.dir))

    def test_after_disconnect_the_guide_no_longer_reads_with_the_plex_servers_token(self):
        from app.guide import plexguide
        self.with_server()
        self.sidecar_identity()
        self.assertEqual(plexguide.token(self.app.store.get()), SIDECAR_TOKEN)
        status, body, _ = self.request("POST", "/api/plex/disconnect")
        self.assertEqual(status, 200, body)
        self.assertEqual(plexguide.token(self.app.store.get()), "")
        status, body, _ = self.request("GET", "/api/guide/plex")
        self.assertEqual((status, body["connected"], body["via"]), (200, False, ""))

    def test_disconnect_with_the_plex_server_off_stops_the_guide_reading_with_its_token_too(self):
        from app.guide import plexguide
        self.app.plex = None
        self.sidecar_identity()
        status, body, _ = self.request("POST", "/api/plex/disconnect")
        self.assertEqual(status, 200, body)
        self.assertIn("stays listed in your Plex account", body["message"])
        self.assertEqual(plexguide.token(self.app.store.get()), "")
        self.assertEqual(self.request("POST", "/api/plex/disconnect")[0], 409)      # nothing left to disconnect
        self.assertNotIn("Signed out", body["message"])     # nobody was signed in

    def test_disconnect_with_the_plex_server_but_no_identity_url_stops_the_guide_reading_with_its_token(self):
        from app.guide import plexguide
        self.app.plex = FakeService(connect.Connector(lambda: {"identity_url": "", "identity_dir": self.dir},
                                                      self.dir, plex_tv=self.fake.url))
        self.sidecar_identity()
        plexguide.save_account(USER_TOKEN)
        status, body, _ = self.request("POST", "/api/plex/disconnect")
        self.assertEqual(status, 200, body)
        self.assertIn("stays listed in your Plex account", body["message"])
        self.assertEqual(plexguide.token(self.app.store.get()), "")

    def test_disconnect_with_the_plex_server_off_says_so_when_its_token_could_not_be_put_aside(self):
        from unittest import mock
        from app.guide import plexguide
        self.app.plex = None
        self.sidecar_identity()
        plexguide.save_account(USER_TOKEN)
        with mock.patch.object(connect, "mark_disconnected", mock.Mock(side_effect=OSError("disk full"))):
            status, body, _ = self.request("POST", "/api/plex/disconnect")
        self.assertEqual(status, 500, body)
        self.assertIn("sign-in was forgotten", body["error"])
        self.assertIn("still", body["error"])
        self.assertEqual(plexguide.account_token(), "")
        self.assertEqual(plexguide.token(self.app.store.get()), SIDECAR_TOKEN)      # what the message says
        # pressed again: there is no sign-in to forget any more, and the message does not claim one
        with mock.patch.object(connect, "mark_disconnected", mock.Mock(side_effect=OSError("disk full"))):
            status, body, _ = self.request("POST", "/api/plex/disconnect")
        self.assertEqual(status, 500, body)
        self.assertNotIn("forgotten", body["error"])
        self.assertIn("still", body["error"])

    def test_disconnect_says_so_when_coax_could_not_be_taken_out_of_the_plex_account(self):
        from unittest import mock
        from app.guide import plexguide
        self.with_server()
        self.sidecar_identity()
        plexguide.save_account(USER_TOKEN)
        failing = mock.Mock(side_effect=connect.ConnectError("listing the devices on your Plex account: no answer"))
        with mock.patch.object(self.app.plex.connector, "disconnect", failing):
            status, body, _ = self.request("POST", "/api/plex/disconnect")
        self.assertEqual(status, 502, body)
        self.assertIn("no answer", body["error"])
        self.assertIn("sign-in was forgotten", body["error"])
        self.assertEqual(plexguide.account_token(), "")


if __name__ == "__main__":
    unittest.main()
