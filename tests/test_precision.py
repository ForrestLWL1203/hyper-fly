"""Adapted from Hyper-Echo f0fb9c37 tests/test_execution_orders.py:45-70."""

import json
import unittest
from decimal import Decimal as D
from pathlib import Path

from fly.model import Event
from fly.precision import decimal, quantize_perp_price, quantize_size


class PrecisionTests(unittest.TestCase):
    def test_conservative_prices(self):
        for raw, digits, bid, ask in [
            ("123.4567", 3, "123.45", "123.46"),
            ("123456", 2, "123456", "123456"),
            ("100001.5", 5, "100001", "100002"),
            ("64321.65", 5, "64321", "64322"),
        ]:
            self.assertEqual(quantize_perp_price(raw, digits, is_buy=True), D(bid))
            self.assertEqual(quantize_perp_price(raw, digits, is_buy=False), D(ask))

    def test_size_rounds_down(self):
        self.assertEqual(quantize_size("0.019999999999999999", 5), D("0.01999"))
        for value in ("0.000001", "0", "-1", "NaN", "Infinity", True, 0.2):
            with self.assertRaises(ValueError):
                quantize_size(value, 5)
        for value in ("", " 4", None, "1e30", "NaN"):
            with self.assertRaises(ValueError):
                decimal(value)

    def test_parse_spec(self):
        command = json.loads((Path(__file__).parent / "fixtures/open-command.json").read_text())
        row = dict(event_id="test", seq=1, recv_ms=1735689600000, kind="Command", payload=command)
        self.assertEqual(Event.parse(row).payload["command_id"], "open-001")
        for patch in ({"action": "BOGUS"}, {"oops": 1}, {"qty": 1.1}, {"qty": "NaN"}, {"qty": "-1"}):
            with self.assertRaises(ValueError):
                Event.parse(dict(row, payload=command | patch))
