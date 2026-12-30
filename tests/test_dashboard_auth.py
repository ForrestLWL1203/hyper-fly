"""The HTTPS boundary protects every API, including event streams and writes."""

from importlib.util import find_spec
from io import BytesIO
import json
from unittest import TestCase, skipUnless
from unittest.mock import patch

from fly.dashboard import auth, __main__ as http
from fly.launcher.core.model import DeployConfig
from tests import test_dashboard_control as control


class DashboardSessions(TestCase):
    setUp = control.DashboardControl.setUp
    exchange = control.DashboardControl.request
    origin = "https://fly.example.com"

    @classmethod
    def setUpClass(cls):
        cls.secret = "test-session"
        cls.verifier = "$2b$04$" + "A" * 53
        if find_spec("bcrypt"):
            import bcrypt
            cls.verifier = bcrypt.hashpw(cls.secret.encode(), bcrypt.gensalt(4)).decode()
        cls.proxy = {
            "X-HyperFly-Origin": cls.origin,
            "X-HyperFly-Client": "192.0.2.3",
            "Authorization": "HyperFly admin:" + cls.verifier,
            "Origin": cls.origin,
        }

    def request(self, route, data=None, *, status=200, cookie="", headers=None):
        fields = self.proxy | (headers or {})
        if cookie:
            fields["Cookie"] = cookie
        if route.startswith("session"):
            fields["X-HyperFly-Token"] = None
        top, content = self.exchange(data, path="/api/" + route, expected=status,
                                     headers=fields, download=True)
        self.assertNotIn(b"WWW-Authenticate", top)
        self.assertNotIn(self.verifier.encode(), top + content)
        self.assertNotIn(self.secret.encode(), top + content)
        return top, json.loads(content) if content else None

    def login(self, remember=False, cookie=""):
        data = dict(username="admin", password=self.secret, remember=remember)
        top, reply = self.request("session/login", data, cookie=cookie)
        self.assertEqual(reply, {"ok": True})
        line = top.split(b"Set-Cookie: ")[1].split(b"\r\n")[0].decode()
        for flag in (auth.NAME, "Secure", "HttpOnly", "SameSite=Strict", "Path=/"):
            self.assertIn(flag, line)
        self.assertEqual("Max-Age=" in line, remember)
        return line.split(";")[0]

    def test_no_prompt_or_sensitive_data_before_login(self):
        self.assertEqual(self.request("session")[1], {"required": True, "authenticated": False})
        self.assertEqual(self.exchange(path="/api/session"), {"required": False, "authenticated": True})
        for route in ("session/check", "dashboard", "status", "events", "positions", "decisions",
                      "settings", "account", "root-prompt", "credential-wrap-key"):
            self.request(route, status=401)
        for route in ("control", "account", "settings"):
            self.request(route, self.command, status=401)
        self.ctl.submit.assert_not_called()

    def test_bad_site_and_cross_origin_are_rejected(self):
        self.request("session/check", headers={"Authorization": None}, status=400)
        self.request("session/login", {}, headers={"Origin": "https://other.invalid"}, status=403)
        self.request("session/logout", {}, headers={"Origin": None}, status=403)
        self.request("session/login", {}, headers={"X-HyperFly-Client": None}, status=403)
        self.request("session/logout", {}, headers={"Sec-Fetch-Site": "cross-site"}, status=403)
        self.exchange({}, path="/api/session/login", expected=403)
        self.exchange(path="/api/session/check", expected=403)

    @skipUnless(find_spec("bcrypt"), "requires Dashboard dependencies")
    def test_issue_rotate_revoke_and_reject_replay(self):
        first = self.login()
        self.request("session/check", cookie=first, status=204)
        self.request("session/check", cookie=first + "; " + first, status=401)
        self.request("session/check", cookie=first, status=401, headers={
            "Authorization": "HyperFly admin:$2b$04$" + "B" * 53,
        })
        self.assertTrue(self.request("session", cookie=first)[1]["authenticated"])
        second = self.login(True, cookie=first)
        self.assertNotEqual(first, second)
        self.request("dashboard", cookie=first, status=401)
        self.request("dashboard", cookie=second)
        self.request("control", self.command, cookie=second, status=403,
                     headers={"X-HyperFly-Token": "untrusted"})
        self.ctl.submit.assert_not_called()
        self.request("session/logout", {}, cookie=second, headers={"Origin": None}, status=403)
        self.request("session/check", cookie=second, status=204)
        top, body = self.request("session/logout", {}, cookie=second)
        self.assertIn(b"Max-Age=0", top)
        self.assertTrue(body["ok"])
        self.request("dashboard", cookie=second, status=401)
        self.request("control", self.command, cookie=second, status=401)

    @skipUnless(find_spec("bcrypt"), "requires Dashboard dependencies")
    def test_bad_credentials_and_rate_limit(self):
        body = dict(username="admin", password="no", remember=False)
        for invalid in ({}, dict(body, password="中" * 25), dict(body, remember=1),
                        dict(body, extra=True), dict(body, password=[]), b"{"):
            self.request("session/login", invalid, status=400)
        with patch.object(auth, "monotonic", return_value=100):
            for _ in range(5):
                self.request("session/login", body, status=401)
            self.request("session/login", body, headers={"X-Forwarded-For": "192.0.2.7"}, status=429)
            self.request("session/login", body, headers={"X-HyperFly-Client": "192.0.2.7"}, status=401)
        with patch.object(auth, "monotonic", return_value=160):
            self.login()

    @skipUnless(find_spec("bcrypt"), "requires Dashboard dependencies")
    def test_expiration_affects_open_stream_and_future_requests(self):
        with patch.object(auth, "monotonic", return_value=100):
            first = self.login()
            second = self.login(True)
        with patch.object(auth, "monotonic", return_value=100 + auth.LIFETIME):
            self.request("session/check", cookie=first, status=401)
            self.request("session/check", cookie=second, status=204)

        handler = http._Handler.__new__(http._Handler)
        handler.command = "GET"
        handler.request_version = "HTTP/1.1"
        handler.requestline = "GET /api/events HTTP/1.1"
        handler.wfile = BytesIO()
        handler.connection = object()
        handler.server = self.server
        handler.site = auth.Site(self.origin, "admin", self.verifier.encode())
        handler.session_token = second.partition("=")[2]
        board = next(iter(self.server.boards.values()))
        with (
            patch.object(auth, "monotonic", side_effect=[101, 100 + auth.REMEMBER]),
            patch.object(http, "select", return_value=([], [], [])),
            patch.object(board, "get", side_effect=[{"now": 1, "n": 1}, {"now": 2, "n": 2}]),
        ):
            handler._events(board, {})
        stream = handler.wfile.getvalue()
        self.assertIn(b"event: status", stream)
        self.assertIn(b"event: expired", stream)
        self.assertNotIn(b"event: delta", stream)
        self.request("session/check", cookie=second, status=401)

    def test_launcher_password_is_explicit_and_bounded(self):
        config = dict(mode="vps", host="192.0.2.1", domain="fly.example.com")
        self.assertEqual(DeployConfig.parse(config).dash_password, "")
        self.assertEqual(DeployConfig.parse(config | dict(dash_password="short")).dash_password, "short")
        for password in ("tiny", "abcde\n", "中" * 25):
            with self.assertRaises(ValueError):
                DeployConfig.parse(config | dict(dash_password=password))
