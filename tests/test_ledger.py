"""Direct ledger checks using hand-calculated paper scenarios."""

import unittest
from dataclasses import replace
from decimal import Decimal as D
from decimal import localcontext
from random import Random

from fly.ledger import Account, apply_fill, apply_funding, value_account
from fly.precision import CONTEXT


class LedgerTests(unittest.TestCase):
    def setUp(self):
        self.account = Account(D("5000"))

    def test_b_partial_add_funding_partial_profit_and_gap_exit(self):
        a = self.account
        self.assertEqual(apply_fill(a, D(".02"), D("85000"), D(".765")), 0)
        self.assertEqual((a.cash, a.qty, a.entry_px), (D("4999.235"), D(".02"), D("85000")))
        self.assertEqual(apply_fill(a, D(".005"), D("84500"), D(".190125")), 0)
        self.assertEqual((a.qty, a.entry_px), (D(".025"), D("84900")))
        self.assertEqual(a.equity(D("84500")), D("4989.044875"))
        self.assertEqual(apply_funding(a, a.qty, D("84000"), D(".0001")), D("-.21"))
        self.assertEqual(a.cash, D("4998.834875"))
        self.assertEqual(apply_fill(a, D("-.01"), D("85900"), D(".38655")), D("10"))
        self.assertEqual((a.cash, a.qty, a.entry_px), (D("5008.448325"), D(".015"), D("84900")))
        self.assertEqual(a.equity(D("85900")), D("5023.448325"))
        self.assertEqual(apply_fill(a, D("-.015"), D("83900"), D(".566325")), D("-15"))
        self.assertEqual((a.qty, a.cost, a.entry_px), (0, 0, 0))
        self.assertEqual((a.realized, a.fees, a.funding), (D("-5"), D("1.908"), D("-.21")))
        self.assertEqual(a.cash, D("4992.882"))
        self.assertEqual(a.equity(D("83900")), a.cash)

    def test_c_three_maker_fills_and_taker_stop(self):
        a = self.account
        for qty, fee, position, cash in [
            (".006", ".07605", ".006", "4999.92395"),
            (".004", ".0507", ".010", "4999.87325"),
            (".002", ".02535", ".012", "4999.8479"),
        ]:
            apply_fill(a, D(qty), D("84500"), D(fee))
            self.assertEqual((a.qty, a.cash), (D(position), D(cash)))
        self.assertEqual(a.fees, D(".1521"))
        apply_fill(a, D("-.012"), D("83900"), D(".45306"))
        self.assertEqual((a.qty, a.cost, a.realized, a.fees), (0, 0, D("-7.2"), D(".60516")))
        self.assertEqual(a.cash, D("4992.19484"))

    def test_short_rebate_partial_cover_and_delayed_funding(self):
        a = self.account
        apply_fill(a, D("-.02"), D("85000"), D("-.1"))
        apply_fill(a, D("-.01"), D("84700"), D("0"))
        self.assertEqual((a.entry_px, a.cash), (D("84900"), D("5000.1")))
        self.assertEqual(a.unrealized(D("84000")), D("27"))
        self.assertEqual(apply_fill(a, D(".02"), D("84700"), D(".3")), D("4"))
        self.assertEqual((a.qty, a.entry_px), (D("-.01"), D("84900")))
        self.assertEqual(apply_funding(a, D("-.03"), D("84000"), D(".0001")), D(".252"))
        self.assertEqual(apply_funding(a, a.qty, D("85000"), D("-.0001")), D("-.085"))
        self.assertEqual(a.cash, D("5003.967"))
        self.assertEqual(apply_fill(a, D(".01"), D("85000"), D("0")), D("-1"))
        self.assertEqual(a.cash, D("5002.967"))

    def test_last_close_releases_all_fractional_cost(self):
        a = self.account
        for qty, px in [(1, 101), (2, 100), (-1, 101), (-2, 102)]:
            apply_fill(a, D(qty), D(px), D(0))
        self.assertEqual((a.qty, a.cost, a.realized, a.cash), (0, 0, D(4), D(5004)))

    def test_fractional_cost_cash_identity_after_each_fill(self):
        a = self.account
        with localcontext(CONTEXT):
            for qty, px in [
                (".00031", 88709),
                (".00070", 85061),
                ("-.00078", 89251),
                (".00075", 88922),
                ("-.00002", 83249),
                (".00071", 82141),
                ("-.00092", 87863),
            ]:
                apply_fill(a, D(qty), D(px), abs(D(qty)) * px * D(".00045"))
                self.assertEqual(a.cash, a.initial_cash + a.realized - a.fees + a.funding)
            apply_funding(a, a.qty, D("87863"), D("0.0000123"))
            self.assertEqual(a.cash, a.initial_cash + a.realized - a.fees + a.funding)

    def test_seeded_partial_fills_conserve_signed_trade_cash_to_the_last_digit(self):
        a, rng = self.account, Random(3)
        with localcontext(CONTEXT):
            proceeds = D(0)
            for i in range(2000):
                qty = rng.randrange(1, 100) * D(".00001")
                if a.qty and rng.randrange(2):
                    qty = -min(qty, a.qty)
                px = D(rng.randrange(79000, 90000))
                apply_fill(a, qty, px, abs(qty) * px * D(".00045"))
                proceeds -= qty * px
                self.assertEqual(a.realized, proceeds + a.cost, i)
                self.assertEqual(a.cash, a.initial_cash + proceeds + a.cost - a.fees, i)
            if a.qty:
                proceeds += a.qty * px
                apply_fill(a, -a.qty, px, D(0))
            self.assertEqual((a.cost, a.realized), (0, proceeds))

    def test_invalid_or_reversing_fill_has_no_side_effect(self):
        a = self.account
        apply_fill(a, D(".02"), D(85000), D(".765"))
        before = replace(a)
        for qty, px, fee in [
            ("-.021", "83000", "1"),
            ("0", "1", "1"),
            (".1", "0", "0"),
            ("1", "1", "NaN"),
            ("NaN", "1", "0"),
        ]:
            with self.subTest(qty=qty, px=px, fee=fee), self.assertRaises(ValueError):
                apply_fill(a, D(qty), D(px), D(fee))
            self.assertEqual(a, before)
        with self.assertRaises(ValueError):
            apply_funding(a, a.qty, D("-1"), D(".0001"))
        self.assertEqual(a, before)

    def test_g_marked_value_separates_reserves_and_external_expenses(self):
        a = self.account
        a.qty, a.cost, a.expenses = D(".25"), D("25000"), D("1.25")
        tiers = [{"lowerBound": "0", "maxLeverage": "20"}]
        summary = value_account(a, D("97000"), D(5), tiers, reserved=D("5"))
        self.assertEqual(summary["unrealized"], D("-750"))
        self.assertEqual(summary["equity"], D("4250"))
        self.assertEqual(summary["margin"], D("4850"))
        self.assertEqual(summary["maintenance"], D("606.25"))
        self.assertEqual(summary["available"], D("-605"))
        self.assertEqual(summary["net_after_costs"], D("-751.25"))
        self.assertEqual(a.cash, D("5000"))
        apply_fill(a, D("-.00905"), D("97000"), D(".3950325"))
        self.assertEqual((a.qty, a.equity(D("97000"))), (D(".24095"), D("4249.6049675")))

    def test_explicit_zero_cash_is_not_reinitialized(self):
        a = Account(D("5000"), cash=D(0), realized=D("-5000"))
        self.assertEqual(a.equity(D("85000")), 0)
