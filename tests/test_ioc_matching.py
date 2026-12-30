"""IOC examples adapted from Hyper-Echo f0fb9c37 tests/test_mirror_venue.py:263-277."""

import unittest
from decimal import Decimal as D

from fly.matching import make_book, match_ioc


class IocMatchingTests(unittest.TestCase):
    def test_unsorted_partial_and_shared_snapshot(self):
        book = make_book("b", [["99.99", "10"]], [["101", "10"], ["100", "0.25"]])
        self.assertEqual(match_ioc(book, 1, D(1), D("100.5")), [(D(100), D("0.25"))])
        self.assertEqual(match_ioc(book, 1, D(1), D("100.5")), [])
        self.assertEqual(match_ioc(book, 1, D("0.1"), D(101)), [(D(101), D("0.1"))])

    def test_sell_and_preview_walk_best_first(self):
        book = make_book("a", [["98", "2"], ["99", "0.3"], ["97", "1"]], [["100", "1"]])
        expected = [(D(99), D("0.3")), (D(98), D("0.7"))]
        for consume in (False, False, True):
            self.assertEqual(match_ioc(book, -1, D(1), D(98), consume=consume), expected)
        self.assertEqual(match_ioc(book, -1, D(2), D(98)), [(D(98), D("1.3"))])
        self.assertEqual(match_ioc(book, 1, D(1), D(100)), [(D(100), D(1))])

    def test_new_snapshot_resets_depth_only_for_new_orders(self):
        bids, asks = [["99", "0.01"]], [["100", "0.02"]]
        old = make_book("old", bids, asks)
        self.assertEqual(match_ioc(old, 1, D("0.03"), D(100)), [(D(100), D("0.02"))])
        new = make_book("new", bids, asks)
        self.assertEqual(match_ioc(new, 1, D("0.03"), D(100)), [(D(100), D("0.02"))])
        self.assertEqual(match_ioc(old, 1, D("0.03"), D(100)), [])

    def test_invalid_book(self):
        bid, ask = ["99", "0.1"], ["100", "0.2"]
        for bids, asks in [
            ([], [ask]),
            ([bid], []),
            ([ask], [bid]),
            ([bid], [bid]),
            ([bid], [ask, ["100.0", "0.5"]]),
            ([bid, bid], [ask]),
            ([bid], [["100"]]),
            ([bid], [["100", "0.1", "extra"]]),
            ([bid], [["100", "-1"]]),
            ([bid], [["100", "NaN"]]),
            ([bid], [["NaN", "1"]]),
            ([bid], [["100", 0.1]]),
            ([bid], [["100", "0"]]),
            ([["0", "0.1"]], [ask]),
        ]:
            with self.subTest(bids=bids, asks=asks), self.assertRaises(ValueError):
                make_book("b", bids, asks)

    def test_invalid_order_cannot_consume(self):
        book = make_book("b", [["99", "1"]], [["100", "1"]])
        for side, qty, limit in [
            (0, D(1), D(99)),
            (1, D(0), D(100)),
            (1, D(-1), D(100)),
            (-1, D(1), D(0)),
        ]:
            with self.subTest(side=side, qty=qty, limit=limit), self.assertRaises(ValueError):
                match_ioc(book, side, qty, limit)
        self.assertEqual(match_ioc(book, 1, D(1), D(100)), [(D(100), D(1))])
