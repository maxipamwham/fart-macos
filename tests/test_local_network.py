"""Run the real UI with a disposable archive and TLS on loopback only."""
import http.client
import ipaddress
import socket
import ssl
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

import test_archive_settings as fixtures
import local_network as lan

app = fixtures.app


class ReaderTests(unittest.TestCase):
    def setUp(self):
        fixture = fixtures.SettingsTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.create()
        self.mac = app.ThreadingHTTPServer((lan.LOCAL, 0), app.Handler)
        self.addCleanup(self.mac.server_close)
        self.addCleanup(self.mac.shutdown)
        threading.Thread(target=self.mac.serve_forever, daemon=True).start()
        self.addCleanup(lan.sharing.stop)
        subnet = ipaddress.ip_network("127.0.0.0/8")
        self.enterContext(patch.object(lan, "network", return_value=(lan.LOCAL, subnet)))
        self.enterContext(patch.object(lan.Sharing, "start", autospec=True,
                          side_effect=self.start_ephemeral))
        self.cookie = ""
        self.port = self.mac.server_port

    original = staticmethod(lan.Sharing.start)

    def start_ephemeral(self, sharing, port, token):
        self.original(sharing, port, token, bind=0)

    def setting(self, state, origin=None):
        c = http.client.HTTPConnection(lan.LOCAL, self.port, timeout=5)
        try:
            c.request("POST", "/settings/network",
                      urlencode(dict(archive_token=app.SESSION.token, sharing=state)),
                      {"Content-Type": "application/x-www-form-urlencoded",
                       "Origin": origin or f"http://{lan.LOCAL}:{self.port}"})
            r = c.getresponse()
            r.read()
            return r.status
        finally:
            c.close()

    def request(self, path="/", data=None, host=None):
        s = lan.sharing.listener
        c = http.client.HTTPSConnection(lan.LOCAL, s.server_port, timeout=6,
                                        context=ssl._create_unverified_context())
        try:
            c.connect()
            self.assertEqual(lan.hashlib.sha256(c.sock.getpeercert(True)).digest().hex(":").upper(), s.fingerprint)
            c.request("GET" if data is None else "POST", path, data,
                      {"Cookie": self.cookie, "Host": host or s.address,
                       "Origin": "https://" + s.address,
                       "Content-Type": "application/x-www-form-urlencoded"})
            r = c.getresponse()
            if r.getheader("Set-Cookie"):
                cookie = r.getheader("Set-Cookie")
                self.assertIn("Secure; HttpOnly; SameSite=Strict", cookie)
                self.cookie = cookie.split(";")[0]
            return r.status, r.read()
        finally:
            c.close()

    def test_settings_and_read_only(self):
        self.assertIsNone(lan.sharing.listener)
        self.assertIn(b"Allow local network access", lan.fetch(self.port, "/settings"))
        self.assertEqual(self.setting("on", "http://outside.invalid"), 403)
        self.assertEqual(self.setting("on"), 303)
        s = lan.sharing.listener
        code = "code=" + s.code
        self.assertEqual(self.request()[0], 401)
        self.assertEqual(self.request(host="wrong")[0], 403)
        self.assertEqual(self.request("/_pair", code)[0], 303)
        self.assertEqual(self.request("/_pair", code)[0], 403)
        status, page = self.request("/?q=sample")
        self.assertEqual(status, 200)
        self.assertIn(b"Read only", page)
        self.assertNotIn(app.SESSION.token.encode(), page)
        self.assertEqual(self.request("/settings")[0], 403)
        self.assertEqual(self.request("/settings/open", "test=1")[0], 403)
        self.assertEqual(self.request("/process-pdf", "test=1")[0], 403)
        self.assertEqual(self.request("/workspaces")[0], 200)
        app.SESSION.activate(app.DB)
        self.assertEqual(self.request()[0], 409)
        self.assertEqual(self.setting("off"), 303)
        with self.assertRaises(OSError):
            socket.create_connection((lan.LOCAL, s.server_port), timeout=1)

    def test_guess_limit(self):
        self.assertEqual(self.setting("on"), 303)
        code = lan.sharing.listener.code
        for _ in range(5):
            self.request("/_pair", "code=invalid")
        self.assertEqual(self.request("/_pair", "code=" + code)[0], 403)
        self.assertIsNone(lan.sharing.listener.session)
