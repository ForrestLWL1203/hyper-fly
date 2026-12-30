import unittest
from decimal import Decimal as D

from fly.risk import budget_reason
from tests.support import config


class BufferTests(unittest.TestCase):
    def test_boundaries(self):
        cfg = config(
            risk_target={"mode": "equity_fraction", "value": "0.02"},
            risk_buffer={"mode": "target_fraction", "value": "0.10"},
        )
        target, buffer = cfg.budget(D(5000))
        self.assertEqual((target, buffer), (D(100), D(10)))
        for used, expected in [
            ("100", "OK"),
            ("100.001", "APPROVED_IN_BUFFER"),
            ("110", "APPROVED_IN_BUFFER"),
            ("110.001", "RISK_BUDGET"),
        ]:
            self.assertEqual(budget_reason(D(used), target, buffer), expected)
