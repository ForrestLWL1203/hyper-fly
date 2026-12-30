"""Synthetic Agent credentials and mocked /info. No network or real keys."""

from importlib.util import find_spec
import json
import secrets
import sys
from threading import Event
import unittest
from unittest.mock import Mock, patch

from fly.dashboard import agent_verify as av


MAIN = "0x" + "AB" * 20
AGENT = "0x" + "CD" * 20
SAMPLE = "a7" * 32
NOW = 1_800_000_000_000


def response(value, *, status=200, length=None):
    payload = value if isinstance(value, bytes) else json.dumps(value).encode()
    result = Mock(status=status, length=length)
    result.read.return_value = payload
    return result


class LocalChecks(unittest.TestCase):
    def setUp(self):
        self.http = self.enterContext(patch.object(av, "HTTPSConnection"))

    def tearDown(self):
        self.http.assert_not_called()

    def test_invalid_addresses_or_main_key_are_rejected_before_info(self):
        for address in (MAIN.lower(), "0x" + "0" * 40, "x", None, "0x" + "g" * 40):
            with self.subTest(address=address), self.assertRaisesRegex(ValueError, "^AGENT_ADDRESS$"):
                av.verify_agent(MAIN, address, SAMPLE)
        for secret in (None, "xx", "0x" + "g" * 64, SAMPLE + "\n"):
            with self.assertRaisesRegex(ValueError, "^AGENT_PRIVATE_KEY$"):
                av.verify_agent(MAIN, AGENT, secret)

    def test_missing_optional_dependency_does_not_trigger_network(self):
        with patch.dict(sys.modules, {"eth_keys": None}):
            with self.assertRaisesRegex(ValueError, "^AGENT_DEPENDENCY$"):
                av.verify_agent(MAIN, AGENT, SAMPLE)

    @unittest.skipUnless(find_spec("eth_keys"), "optional wallet dependency")
    def test_matching_and_mismatched_generated_key(self):
        from eth_keys import keys

        raw = secrets.token_bytes(32)
        address = keys.PrivateKey(raw).public_key.to_address()
        with patch.object(av, "_read_authorization", return_value=NOW) as info:
            with patch.object(av.time, "time_ns", return_value=(NOW - 1) * 1_000_000):
                for key in (raw.hex(), "0x" + raw.hex().upper()):
                    self.assertEqual(av.verify_agent(MAIN, address, key), NOW)
            with self.assertRaisesRegex(ValueError, "^AGENT_KEY_MISMATCH$"):
                av.verify_agent(MAIN, AGENT, raw.hex())
            for bad_key in ("00" * 32, "ff" * 32):
                with self.assertRaisesRegex(ValueError, "^AGENT_PRIVATE_KEY$"):
                    av.verify_agent(MAIN, AGENT, bad_key)
            self.assertEqual(info.call_count, 2)
            info.assert_called_with(MAIN.lower(), address)


class AuthorizationChecks(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(av, "_matches", return_value=None))
        self.enterContext(patch.object(av.time, "time_ns", return_value=NOW * 1_000_000))
        self.http = self.enterContext(patch.object(av, "HTTPSConnection"))
        self.conn = self.http.return_value
        self.replies = [
            {"role": "user"}, {"role": "agent", "data": {"user": MAIN}},
            "unifiedAccount", [{"address": AGENT, "validUntil": NOW + 1}],
        ]

    def verify(self, *replies):
        self.conn.getresponse.side_effect = list(replies)
        return av.verify_agent(MAIN, AGENT, SAMPLE)

    def test_fixed_endpoint_receives_only_public_addresses(self):
        self.assertEqual(self.verify(*map(response, self.replies)), NOW + 1)
        self.assertEqual(self.http.call_args.args, ("api.hyperliquid.xyz",))
        expected = [
            ("userRole", MAIN), ("userRole", AGENT),
            ("userAbstraction", MAIN), ("extraAgents", MAIN),
        ]
        self.assertEqual(len(self.conn.request.call_args_list), len(expected))
        for call, (kind, address) in zip(self.conn.request.call_args_list, expected):
            method, path, payload, headers = call.args
            self.assertEqual((method, path), ("POST", "/info"))
            self.assertEqual(headers, {"Content-Type": "application/json"})
            self.assertEqual(json.loads(payload), {"type": kind, "user": address.lower()})
        self.conn.close.assert_called_once()

    def test_unsupported_accounts_and_invalid_authorizations(self):
        for index, replacement, code in [
            (0, {"role": "subAccount"}, "NOT_MASTER"),
            (1, {"role": "user"}, "OWNER_MISMATCH"),
            (1, {"role": "agent", "data": {"user": AGENT}}, "OWNER_MISMATCH"),
            (2, "disabled", "NOT_UNIFIED"),
            (3, [], "NOT_AUTHORIZED"),
            (3, [{"address": MAIN, "validUntil": NOW + 1}], "NOT_AUTHORIZED"),
            (3, [{"address": AGENT, "validUntil": NOW}], "EXPIRED"),
            (3, [{"address": AGENT, "validUntil": True}], "UNAVAILABLE"),
            (3, self.replies[3] * 2, "UNAVAILABLE"),
            (3, [{"address": AGENT}], "UNAVAILABLE"),
        ]:
            rows = self.replies.copy()
            rows[index] = replacement
            with self.subTest(code=code), self.assertRaisesRegex(ValueError, "^AGENT_" + code + "$"):
                self.verify(*map(response, rows))

    def test_bad_responses_do_not_leak_details_or_follow_redirects(self):
        for invalid in [
            response(None, status=302), response(None, length=av._LIMIT + 1),
            response(b"x" * (av._LIMIT + 1)), response("x", length=8),
            response(b'{"role":"subAccount","role":"user"}'), TimeoutError(SAMPLE),
        ]:
            self.conn.request.reset_mock()
            with self.assertRaisesRegex(ValueError, "^AGENT_UNAVAILABLE$") as caught:
                self.verify(invalid)
            self.assertIsNone(caught.exception.__context__)
            self.conn.request.assert_called_once()

    def test_wall_deadline_bounds_slow_read(self):
        gate = Event()
        self.conn.getresponse.side_effect = lambda: gate.wait(1)
        try:
            with patch.object(av, "_TIMEOUT", 0.02):
                with self.assertRaisesRegex(ValueError, "^AGENT_UNAVAILABLE$"):
                    av.verify_agent(MAIN, AGENT, SAMPLE)
                self.assertFalse(gate.is_set())
        finally:
            gate.set()
