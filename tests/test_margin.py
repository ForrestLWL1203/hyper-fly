"""Adapted from Hyper-Echo f0fb9c37 hyper/tests/test_mirror_margin.py:46–49."""

import unittest
from decimal import Decimal as D

from fly.margin import maintenance, max_leverage


class MarginTests(unittest.TestCase):
    def setUp(self):
        self.tiers = [
            {"lowerBound": "0", "maxLeverage": "20"},
            {"lowerBound": "1000", "maxLeverage": "10"},
        ]

    def test_tier_maintenance_is_continuous(self):
        self.assertEqual(maintenance(D(1000), self.tiers), D(25))
        self.assertEqual(maintenance(D(2000), self.tiers), D(75))
        self.assertEqual(maintenance(D("999.99"), self.tiers), D("24.99975"))
        self.assertEqual(maintenance(D("1000.01"), self.tiers), D("25.0005"))
        self.assertEqual(maintenance(D(0), self.tiers), D(0))

    def test_tier_selection_at_exact_lower_bound(self):
        self.assertEqual(max_leverage(D("999.99"), self.tiers), D(20))
        self.assertEqual(max_leverage(D("1000"), self.tiers), D(10))
        tiers = [{"lowerBound": "2000", "maxLeverage": "5"}, *self.tiers]
        self.assertEqual(maintenance(D("2500"), tiers), D(125))
        self.assertEqual(max_leverage(D("2500"), tiers), D(5))

    def test_malformed_or_missing_tiers_fail_closed(self):
        for tiers in [
            [],
            self.tiers[1:],
            self.tiers * 2,
            [{}],
            [{"lowerBound": "0", "maxLeverage": "0"}],
            [{"lowerBound": "0", "maxLeverage": "NaN"}],
            [*self.tiers, {"lowerBound": "2000", "maxLeverage": "40"}],
        ]:
            for fn in (maintenance, max_leverage):
                with self.subTest(fn=fn.__name__, tiers=tiers), self.assertRaises(ValueError):
                    fn(D("100"), tiers)
        for value in (D("-1"), D("NaN")):
            with self.assertRaises(ValueError):
                maintenance(value, self.tiers)
