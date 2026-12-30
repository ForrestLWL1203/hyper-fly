import unittest
from decimal import Decimal as D

from fly.ledger import Account, apply_fill
from fly.orders import Plan, build_orders
from fly.risk import assess
from tests.support import command, config, rows


class RiskTests(unittest.TestCase):
    def setUp(self):
        self.a = Account(D(5000))
        apply_fill(self.a, D(".02"), D(85000), D(".765"))
        self.cfg = config(risk_target={"mode": "fixed_usd", "value": "25"})
        self.plan = Plan.open(rows()[3]["payload"], self.cfg, D(5000))
        self.plan.paid = D(".765")

    def assessment(self, **patch):
        orders = build_orders(command(**patch), self.cfg, self.plan, 0)
        return assess(self.a, self.cfg, self.plan, D(84500), orders)

    def test_a(self):
        result = self.assessment()
        self.assertEqual(result.reason, "RISK_BUDGET")
        self.assertEqual(result.used, D("33.0375"))
        self.assertFalse(result.approved)
        self.assertEqual(result.qty, D(".04"))

    def test_no_averaging(self):
        self.plan.adverse = False
        self.assertEqual(self.assessment().reason, "ADD_NOT_ALLOWED")

    def test_alo_authorization(self):
        result = self.assessment(
            execution="ALO",
            rest_ttl_ms=1000,
            on_expiry={"action": "IOC_REMAINDER", "limit_px": "84510", "until_ms": 2000},
        )
        self.assertEqual(result.used, D("21.521") + D("11.716590"))

    def test_f_combines_all_legs(self):
        self.cfg = config()
        self.plan.max_added = D(".04")
        self.plan.target = D("39.462715")
        orders = build_orders(rows("ladder_budget")[5]["payload"], self.cfg, self.plan, 0)
        for order in orders:
            self.assertTrue(assess(self.a, self.cfg, self.plan, D(85000), [order]).approved)
        result = assess(self.a, self.cfg, self.plan, D(85000), orders)
        self.assertEqual(result.used, D("41.5397"))
        self.assertEqual(result.reason, "RISK_BUDGET")
        self.plan.buffer = D("3.9462715")
        self.assertEqual(
            assess(self.a, self.cfg, self.plan, D(85000), orders).reason, "APPROVED_IN_BUFFER"
        )

    def test_margin_exposure(self):
        self.plan.target = D(5000)
        self.plan.max_added = D(1)
        self.assertEqual(self.assessment(qty="0.3").reason, "EXPOSURE_LIMIT")
        self.cfg = self.cfg.changed({"leverage": "1"})
        self.assertEqual(self.assessment(qty="0.05").reason, "MARGIN_SHORTFALL")
