"""Run from the repository root with the local Worker on port 18743."""
import hashlib
import os
import secrets
import unittest
from unittest.mock import patch

import requests

from app import auth, discovery
from tests import test_link

LOCAL = "http://127.0.0.1:18743"


class Pairing(unittest.TestCase):
    def test_flow(self):
        case = test_link.LinkApiTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        self.addCleanup(case.tearDown)
        post = requests.post

        def local(url, **kwargs):
            self.assertTrue(url.startswith(discovery.SERVICE + "/"))
            return post(LOCAL + url[len(discovery.SERVICE):], **kwargs)

        def worker(path, **body):
            return post(LOCAL + path, json=body, timeout=5)

        url = "https://coax.example.org"
        secret = secrets.token_hex(32)
        proof = hashlib.sha256(secret.encode()).hexdigest()
        pair = worker("/start", proof=proof).json()
        ticket = pair["ticket"]
        self.assertEqual(worker("/poll", ticket=ticket).json(), {})
        service = case.app.discovery
        with patch.dict(os.environ, COAX_REMOTE_URL=url), patch.object(discovery.requests, "post", local):
            case.store.update(lambda c: c["access"].update(remote_discovery=True))
            service.sync()
            self.assertEqual(case.request("GET", "/api/discovery")[1]["remember"], "")
            session = case.app.sessions.create(case.app.users.id_of("Keith"))
            headers = {"Cookie": "%s=%s" % (auth.COOKIE, session)}
            remember = case.request("GET", "/api/discovery", headers=headers)[1]["remember"]
            handle = remember.split("#")[1]
            self.assertEqual(worker("/resolve", handle=handle).json(), {"url": url})
            self.assertEqual(case.approve(pair["code"], "Sam", away=True)[0], 200)
            self.assertEqual(case.approve(pair["code"], "Sam", away=True)[0], 403)
            self.assertEqual(worker("/poll", ticket=ticket).json(), {"id": case.app.identity["id"], "url": url})
            self.assertEqual(worker("/poll", ticket=proof).status_code, 410)
            link = {"device_code": "remote:" + secret}
            token = case.poll(link)[1]["token"]
            self.assertEqual(case.poll(link)[1], {"status": "expired"})
            case.store.update(lambda c: c["access"].update(remote_discovery=False))
            service.sync()
            self.assertEqual(worker("/resolve", handle=handle).status_code, 404)
            self.assertEqual(worker("/poll", ticket=ticket).status_code, 410)
            self.assertEqual(case.ask("GET", "/me", token)[1]["user"], "Sam")
