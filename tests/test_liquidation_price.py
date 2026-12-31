"""Cross-position boundary checks adapted from Hyper-Echo's test_mirror_margin."""

from copy import deepcopy
from decimal import Decimal as D, localcontext
from unittest import TestCase

from fly.ledger import Account, apply_fill, apply_funding
from fly.margin import liquidation_price, maintenance
from fly.precision import CONTEXT


SINGLE = [dict(lowerBound="0", maxLeverage="20")]
TIERS = SINGLE + [dict(lowerBound="1000", maxLeverage="10")]


class LiquidationPrice(TestCase):
    def boundary(self, account, tiers=SINGLE, mark=D("100")):
        before = deepcopy(account)
        px = liquidation_price(account, mark, tiers)
        self.assertEqual(account, before)
        self.assertGreater(px, 0)
        with localcontext(CONTEXT):
            def gap(price):
                return account.equity(price) - maintenance(abs(account.qty) * price, tiers)

            self.assertLess(abs(gap(px)), D("1e-40"))
            tick = D("0.01").copy_sign(account.qty)
            self.assertLess(gap(px - tick), 0)
            self.assertGreater(gap(px + tick), 0)
        return px

    def test_long_and_short_use_the_maintenance_threshold(self):
        long = self.boundary(Account("100", qty="10", cost="1000"))
        short = self.boundary(Account("100", qty="-10", cost="1000"))
        self.assertLess(abs(long * D("9.75") - 900), D("1e-20"))
        self.assertLess(abs(short * D("10.25") - 1100), D("1e-20"))

    def test_tier_comes_from_the_liquidation_notional_not_the_current_mark(self):
        short = Account("200", qty="-10", cost="1000")
        price = self.boundary(short, TIERS, D("90"))
        self.assertLess(abs(price * D("10.5") - 1225), D("1e-20"))
        self.assertEqual(price, liquidation_price(short, D("150"), TIERS))
        long = Account("200", qty="10", cost="1200")
        self.assertGreater(self.boundary(long, TIERS), D("100"))
        self.assertEqual(self.boundary(Account("225", qty="10", cost="1200"), TIERS), D("100"))
        self.assertLess(self.boundary(Account("300", qty="10", cost="1200"), TIERS, D("120")), D("100"))

    def test_actual_fees_funding_and_partial_close_affect_cross_equity(self):
        account = Account("5000")
        apply_fill(account, D("0.3"), D("48000"), D("6.48"))
        initial = self.boundary(account, TIERS, D("48000"))
        apply_funding(account, D("0.3"), D("48000"), D("0.001"))
        self.assertGreater(self.boundary(account, TIERS, D("48000")), initial)
        apply_fill(account, D("-0.1"), D("49000"), D("2.2"))
        self.assertLess(self.boundary(account, TIERS, D("49000")), initial)

    def test_flat_or_no_positive_boundary_and_invalid_inputs(self):
        for account in (Account("100"), Account("1000", qty="10", cost="1000"),
                        Account("2000", qty="10", cost="1000")):
            self.assertIsNone(liquidation_price(account, D("100"), SINGLE))
        with self.assertRaisesRegex(ValueError, "MISSING_TIERS"):
            liquidation_price(account, D("100"), [])
        with self.assertRaises(ValueError):
            liquidation_price(account, D("0"), SINGLE)
