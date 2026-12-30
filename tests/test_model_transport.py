"""No external requests, account data or credentials."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import socket
import threading
import unittest
from unittest.mock import patch

from fly.models.adapters import build
from fly.models.transport import deepseek_balance, post


MESSAGES = [dict(role=r, content="模拟 BTC JSON") for r in ("system", "user", "user")]
EXAMPLE_KEY = "transport-test-placeholder"


class ModelTransportTests(unittest.TestCase):
    def setUp(self):
        self.context = self.enterContext(patch("fly.models.transport.ssl.create_default_context"))
        self.connect = self.enterContext(patch("fly.models.transport.http.client.HTTPSConnection"))
        self.conn = self.connect.return_value
        self.response = self.conn.getresponse.return_value
        self.response.status = 200
        self.response.length = None
        self.response.read.return_value = b'{"result":true,"other":0.01}'
        self.endpoint = build("deepseek", "deepseek-flash", "low", MESSAGES, 1200)

    def send(self, timeout_ms=2000):
        return post("deepseek", self.endpoint, EXAMPLE_KEY, timeout_ms)

    def test_all_provider_routes_send_only_one_request_with_header_auth(self):
        for provider, model in (
            ("deepseek", "deepseek-flash"),
            ("gpt", "gpt-5.4-mini"),
            ("qwen", "qwen3.8-flash"),
            ("gemini", "gemini-3.6-flash"),
        ):
            with self.subTest(provider=provider):
                self.connect.reset_mock()
                endpoint = build(provider, model, "low", MESSAGES, 2000)
                status, data = post(provider, endpoint, EXAMPLE_KEY, 2000)
                self.assertEqual((status, data), ("OK", {"result": True, "other": 0.01}))
                self.connect.assert_called_once()
                self.assertEqual(self.connect.call_args.args, (endpoint[0],))
                self.assertIs(self.connect.call_args.kwargs["context"], self.context.return_value)
                self.conn.connect.assert_called_once()
                self.conn.request.assert_called_once()
                method, path, body, headers = self.conn.request.call_args.args
                self.assertEqual((method, path, json.loads(body)), ("POST", endpoint[1], endpoint[2]))
                self.assertNotIn(EXAMPLE_KEY, path + body.decode())
                if provider == "gemini":
                    self.assertEqual(headers["x-goog-api-key"], EXAMPLE_KEY)
                    self.assertNotIn("Authorization", headers)
                else:
                    self.assertEqual(headers["Authorization"], "Bearer " + EXAMPLE_KEY)
                    self.assertNotIn("x-goog-api-key", headers)
                self.response.close.assert_called_once()
                self.conn.close.assert_called_once()

    def test_destination_identity_and_header_validation_precede_io(self):
        host, path, body = self.endpoint
        for provider, target in (
            ("deepseek", (host + ".invalid", path, body)),
            ("deepseek", (host, path + "?other=1", body)),
            ("gpt", self.endpoint),
            ("unknown", self.endpoint),
            (
                "gemini",
                ("generativelanguage.googleapis.com", "/v1beta/models/../x:generateContent", body),
            ),
            (
                "gemini",
                ("generativelanguage.googleapis.com", "/v1beta/models/a:generateContent?", body),
            ),
            ("deepseek", (host, path, {"bad": float("nan")})),
            ("deepseek", None),
        ):
            self.assertEqual(post(provider, target, EXAMPLE_KEY, 1000), ("API_ERROR", None))
        for key in (None, "", "wrong key", "key\r\nnew: header", "无效"):
            self.assertEqual(post("deepseek", self.endpoint, key, 1000), ("AUTH_ERROR", None))
        for timeout in (0, -1, None, True):
            self.assertEqual(self.send(timeout), ("REPLY_TIMEOUT", None))
        self.connect.assert_not_called()

    def test_response_size_limit_with_and_without_published_length(self):
        with patch("fly.models.transport._MAX_BYTES", 8):
            self.response.length = 9
            self.assertEqual(self.send(), ("OUTPUT_TOO_LARGE", None))
            self.response.read.assert_not_called()
            self.response.length = None
            self.response.read.return_value = b"123456789"
            self.assertEqual(self.send(), ("OUTPUT_TOO_LARGE", None))
            self.response.read.assert_called_once_with(9)
            self.response.length = 8
            self.response.read.return_value = b'{"ok":1}'
            self.assertEqual(self.send(), ("OK", {"ok": 1}))
            self.response.read.return_value = b"{}"
            self.assertEqual(self.send(), ("INVALID_RESPONSE", None))

    def test_corrupt_or_ambiguous_envelope_never_returned(self):
        for raw in (
            b"[]",
            b"true",
            b"{",
            b"{}{}",
            b'{"a":"\xff"}',
            b'{"u":{"n":1,"n":2}}',
            b'{"x":1e999}',
            b'{"x":NaN}',
            b'{"x":Infinity}',
            b"[" * 1500,
        ):
            self.response.read.return_value = raw
            self.assertEqual(self.send(), ("INVALID_RESPONSE", None))

    def test_no_error_response_read_retry_or_redirect(self):
        for code, expected in (
            (400, "API_ERROR"),
            (401, "AUTH_ERROR"),
            (403, "AUTH_ERROR"),
            (429, "RATE_LIMITED"),
            (302, "HTTP_REDIRECT"),
            (307, "HTTP_REDIRECT"),
            (500, "SERVER_ERROR"),
            (503, "SERVER_ERROR"),
        ):
            self.connect.reset_mock()
            self.response.status = code
            self.assertEqual(self.send(), (expected, None))
            self.conn.request.assert_called_once()
            self.response.read.assert_not_called()
            self.response.close.assert_called_once()
            self.conn.close.assert_called_once()

    def test_balance_route_is_fixed_read_only_bounded_and_never_redirects(self):
        body = {"is_available": False, "balance_infos": []}
        self.response.read.return_value = json.dumps(body).encode()
        self.assertEqual(deepseek_balance(EXAMPLE_KEY), ("OK", body))
        self.assertEqual(self.connect.call_args.args, ("api.deepseek.com",))
        self.assertLessEqual(self.connect.call_args.kwargs["timeout"], 5)
        self.assertEqual(self.connect.call_args.kwargs["context"], self.context.return_value)
        self.conn.request.assert_called_once_with(
            "GET", "/user/balance", None,
            {"Accept": "application/json", "Authorization": "Bearer " + EXAMPLE_KEY},
        )
        self.response.read.assert_called_once_with(8193)
        self.assertEqual(
            post("deepseek", ("api.deepseek.com", "/user/balance", {}), EXAMPLE_KEY, 1000),
            ("API_ERROR", None),
        )
        self.connect.assert_called_once()
        self.connect.reset_mock()
        self.response.status = 307
        self.assertEqual(deepseek_balance(EXAMPLE_KEY), ("HTTP_REDIRECT", None))
        self.conn.request.assert_called_once()
        self.response.read.assert_not_called()
        self.response.status = 200
        self.response.length = 8193
        self.assertEqual(deepseek_balance(EXAMPLE_KEY), ("OUTPUT_TOO_LARGE", None))
        self.response.read.assert_not_called()
        self.response.length = None
        self.response.read.return_value = b"a" * 8193
        self.assertEqual(deepseek_balance(EXAMPLE_KEY), ("OUTPUT_TOO_LARGE", None))
        self.assertEqual(deepseek_balance(EXAMPLE_KEY, cancelled=lambda: True), ("NOT_SENT", None))

    def test_402_and_openai_quota_are_distinct_from_generic_rate_limiting(self):
        endpoint = build("gpt", "gpt-5.4-mini", "low", MESSAGES, 2000)
        self.response.status = 402
        self.assertEqual(self.send(), ("INSUFFICIENT_BALANCE", None))
        self.assertEqual(post("gpt", endpoint, EXAMPLE_KEY, 2000), ("API_ERROR", None))
        self.response.read.assert_not_called()
        self.response.status = 429
        for raw, expected in (
            (b'{"error":{"code":"insufficient_quota"}}', "INSUFFICIENT_BALANCE"),
            (b'{"error":{"code":"credit_balance_exhausted"}}', "INSUFFICIENT_BALANCE"),
            (b'{"error":{"code":"api_key_spend_limit_exceeded"}}', "INSUFFICIENT_BALANCE"),
            (b'{"error":{"code":"slow_down","type":"insufficient_quota"}}', "RATE_LIMITED"),
            (b'{"error":{"type":"insufficient_quota"}}', "INSUFFICIENT_BALANCE"),
            (b'{"error":{"message":"insufficient_quota"}}', "RATE_LIMITED"),
            (b'{"error":{"type":"rate_limit_exceeded"}}', "RATE_LIMITED"),
            (b'{"error":{"type":"insufficient_quota","type":"insufficient_quota"}}', "RATE_LIMITED"),
            (b"{", "RATE_LIMITED"),
            (b" " * 8193, "RATE_LIMITED"),
        ):
            self.response.read.reset_mock()
            self.response.read.return_value = raw
            self.assertEqual(post("gpt", endpoint, EXAMPLE_KEY, 2000), (expected, None))
            self.response.read.assert_called_once_with(8193)
        self.response.read.side_effect = OSError(EXAMPLE_KEY)
        self.assertEqual(post("gpt", endpoint, EXAMPLE_KEY, 2000), ("RATE_LIMITED", None))

    def test_transport_errors_do_not_log_headers_or_exception_content(self):
        text = io.StringIO()
        with redirect_stderr(text), redirect_stdout(text):
            self.conn.request.side_effect = OSError(EXAMPLE_KEY)
            self.assertEqual(self.send(), ("TRANSPORT_ERROR", None))
            self.conn.request.side_effect = TimeoutError(EXAMPLE_KEY)
            self.assertEqual(self.send(), ("REPLY_TIMEOUT", None))
        self.assertEqual(text.getvalue(), "")

    def test_late_connect_cannot_send_and_worker_is_daemon(self):
        release, closed = threading.Event(), threading.Event()
        self.conn.close.side_effect = closed.set
        daemon = []

        def slow_resolution():
            daemon.append(threading.current_thread().daemon)
            release.wait(2)

        self.conn.connect.side_effect = slow_resolution
        try:
            self.assertEqual(self.send(100), ("REPLY_TIMEOUT", None))
            self.assertEqual(daemon, [True])
            self.assertFalse(closed.is_set())
        finally:
            release.set()
        self.assertTrue(closed.wait(1))
        self.conn.request.assert_not_called()

    def test_absolute_deadline_interrupts_trickling_response(self):
        stopped, closed = threading.Event(), threading.Event()
        self.conn.sock.shutdown.side_effect = lambda how: stopped.set()
        self.conn.close.side_effect = closed.set
        self.response.read.side_effect = lambda size: stopped.wait(2) and b"{}"
        self.assertEqual(self.send(100), ("REPLY_TIMEOUT", None))
        self.conn.sock.shutdown.assert_called_once_with(socket.SHUT_RDWR)
        self.assertTrue(closed.wait(1))
        self.conn.request.assert_called_once()

    def test_superseded_during_connect_is_proven_unsent(self):
        cancelled = threading.Event()
        self.conn.connect.side_effect = cancelled.set
        result = post("deepseek", self.endpoint, EXAMPLE_KEY, 1000, cancelled=cancelled.is_set)
        self.assertEqual(result, ("NOT_SENT", None))
        self.conn.request.assert_not_called()
        self.conn.close.assert_called_once()

    def test_timeout_while_still_resolving_cannot_send_after_claim_release(self):
        release, closed = threading.Event(), threading.Event()
        self.conn.connect.side_effect = lambda: release.wait(2)
        self.conn.close.side_effect = closed.set
        try:
            result = post("deepseek", self.endpoint, EXAMPLE_KEY, 100, cancelled=lambda: False)
            self.assertEqual(result, ("NOT_SENT", None))
        finally:
            release.set()
        self.assertTrue(closed.wait(1))
        self.conn.request.assert_not_called()

    def test_dispatch_failure_is_ambiguous_even_if_superseded(self):
        cancelled = threading.Event()

        def interrupted(*args):
            cancelled.set()
            raise TimeoutError

        self.conn.request.side_effect = interrupted
        result = post("deepseek", self.endpoint, EXAMPLE_KEY, 1000, cancelled=cancelled.is_set)
        self.assertEqual(result, ("REPLY_TIMEOUT", None))
        self.conn.request.assert_called_once()
