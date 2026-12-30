"""FIFO, queue visibility and allocation in design sections 6.2, 6.5."""

import unittest
from decimal import Decimal as D
from types import SimpleNamespace

from fly.matching import (
    make_book,
    match_ioc,
    match_trade,
    post_alo,
    refresh_queues,
    remove_order,
)


class AloMatchingTests(unittest.TestCase):
    def setUp(self):
        self.orders = {}
        self.queues = {}
        self.book = make_book(
            "b", [["100", "0.004"], ["98", "0.02"]], [["102", "0.004"], ["104", "0.02"]]
        )

    def place(self, name, side=1, px="100", qty="0.010", time=10):
        order = SimpleNamespace(
            order_id=name,
            side=side,
            remaining=D(qty),
            limit_px=D(px),
            accepted_ms=time,
            accepted_seq=len(self.orders) + 1,
        )
        result = post_alo(self.queues, self.book, order)
        self.orders[name] = order
        return result

    def trade(self, qty, side=-1, px="100", time=20):
        sizes = {oid: order.remaining for oid, order in self.orders.items()}
        fills = match_trade(self.queues, self.orders, side, D(px), D(qty), time)
        self.assertEqual({oid: order.remaining for oid, order in self.orders.items()}, sizes)
        self.assertLessEqual(sum(q for _, q, _ in fills), D(qty))
        for oid, amount, evidence in fills:
            self.assertGreater(amount, D(0))
            self.orders[oid].remaining -= amount
            self.assertGreaterEqual(self.orders[oid].remaining, D(0))
            if not self.orders[oid].remaining:
                remove_order(self.queues, self.orders[oid])
        return fills

    def test_would_cross_or_touch(self):
        for side, px in [(1, "102"), (1, "103"), (-1, "100"), (-1, "99")]:
            with (
                self.subTest(side=side, px=px),
                self.assertRaisesRegex(ValueError, "POST_ONLY_WOULD_TAKE"),
            ):
                self.place("bad", side, px)
        self.assertFalse(self.queues)

    def test_uses_remaining_depth_after_ioc(self):
        match_ioc(self.book, 1, D("0.004"), D(102))
        self.place("between", px="102")
        match_ioc(self.book, 1, D("0.02"), D(104))
        with self.assertRaisesRegex(ValueError, "BOOK_UNAVAILABLE"):
            self.place("empty", px="99")

    def test_cancel_middle_does_not_remove_external_segments(self):
        self.place("first")
        for i, depth in enumerate(["0.006", "0.009"]):
            self.book = make_book(f"bk{i}", [["100", depth]], [["101", "0.1"]])
            refresh_queues(self.queues, self.book, observed_ms=11 + i)
            self.place(f"slot{i}", time=11 + i)
        remove_order(self.queues, self.orders["slot0"])
        self.assertEqual(
            self.trade("0.020"),
            [("first", D("0.010"), "same_price"), ("slot1", D("0.001"), "same_price")],
        )

    def test_sell_order_and_aggressor_direction(self):
        self.place("s", -1, "102")
        self.assertEqual(self.trade("0.01", -1, "102"), [])
        self.assertEqual(self.trade("0.01", 1, "101"), [])
        self.assertEqual(self.trade("0.01", 1, "102"), [("s", D("0.006"), "same_price")])
        self.assertEqual(self.trade("0.01", 1, "102"), [("s", D("0.004"), "same_price")])
        self.assertEqual(self.trade("0.01", 1, "102"), [])

    def test_no_backfill_no_queue_advance_from_book_shrink(self):
        self.place("a")
        for time in (9, 10):
            self.assertEqual(self.trade("1", time=time), [])
        self.book = make_book("b2", [["100", "0.001"]], [["102", "0.1"]])
        refresh_queues(self.queues, self.book)
        self.assertEqual(self.trade("0.003"), [])
        self.assertEqual(self.trade("0.007", time=21), [("a", D("0.006"), "same_price")])

    def test_inside_gap_visible_but_empty(self):
        self.place("a", px="99")
        self.place("b", px="101")
        self.assertEqual(self.trade("0.010", px="101"), [("b", D("0.010"), "same_price")])
        self.assertEqual(self.trade("0.001", px="99"), [("a", D("0.001"), "same_price")])

    def test_unknown_requires_visible_depth_then_fresh_print(self):
        self.assertEqual(self.place("far", -1, "105"), "QUEUE_UNKNOWN")
        self.assertEqual(self.trade("0.100", 1, "106"), [])
        self.book = make_book("b2", [["100", "0.1"]], [["105", "0.005"], ["106", "0.02"]])
        refresh_queues(self.queues, self.book, observed_ms=21)
        self.assertEqual(self.trade("1", 1, "105", time=21), [])
        self.assertEqual(self.trade("0.009", 1, "105", time=22), [("far", D("0.004"), "same_price")])

    def test_same_price_fifo_with_intervening_public_liquidity(self):
        self.place("z")
        self.book = make_book("b2", [["100", "0.007"]], [["102", "0.1"]])
        refresh_queues(self.queues, self.book)
        self.place("a", time=11)
        self.place("b", time=12)
        self.assertEqual(self.trade("0.016"), [("z", D("0.010"), "same_price")])
        self.assertEqual(
            self.trade("0.012", time=21),
            [("a", D("0.010"), "same_price"), ("b", D("0.001"), "same_price")],
        )

    def test_cancel_does_not_remove_external_queue(self):
        self.place("x")
        self.place("y")
        remove_order(self.queues, self.orders["x"])
        self.assertEqual(self.trade("0.006"), [("y", D("0.002"), "same_price")])

    def test_multiple_unknown_orders_share_initial_queue(self):
        self.place("first", px="97.0")
        self.place("second", px="97")
        self.book = make_book("b2", [["97", "0.01"]], [["102", "0.1"]])
        refresh_queues(self.queues, self.book, observed_ms=15)
        self.assertEqual(
            self.trade("0.022", px="97"),
            [("first", D("0.010"), "same_price"), ("second", D("0.002"), "same_price")],
        )

    def test_better_price_unknown_prevents_consuming_worse_price(self):
        self.place("worse", px="98")
        self.book = make_book("b2", [["100", "0.04"]], [["102", "0.1"]])
        refresh_queues(self.queues, self.book, observed_ms=14)
        self.assertEqual(self.place("better", px="99", time=15), "QUEUE_UNKNOWN")
        self.assertEqual(self.trade("1", px="98"), [])

    def test_cancel_replacement_loses_priority(self):
        self.place("first")
        self.place("second")
        remove_order(self.queues, self.orders["first"])
        self.place("replacement", time=11)
        self.assertEqual(
            self.trade("0.016"),
            [("second", D("0.010"), "same_price"), ("replacement", D("0.002"), "same_price")],
        )

    def test_new_order_after_partial_public_consumption(self):
        self.place("first")
        self.assertEqual(self.trade("0.003"), [])
        self.book = make_book("b2", [["100", "0.006"]], [["102", "0.1"]])
        refresh_queues(self.queues, self.book, observed_ms=21)
        self.place("second", time=22)
        self.assertEqual(
            self.trade("0.018", time=23),
            [("first", D("0.010"), "same_price"), ("second", D("0.002"), "same_price")],
        )

    def test_single_trade_across_prices_and_fifo(self):
        self.place("low", px="99")
        self.place("z", qty="0.002")
        self.place("a", qty="0.003")
        self.assertEqual(
            self.trade("0.008", px="99"),
            [
                ("z", D("0.002"), "through_trade_estimate"),
                ("a", D("0.003"), "through_trade_estimate"),
                ("low", D("0.003"), "same_price"),
            ],
        )

    def test_sell_price_priority_shared_volume_with_real_queue(self):
        self.place("high", -1, "104")
        self.place("low", -1, "102")
        self.assertEqual(
            self.trade("0.032", 1, "104"),
            [("low", D("0.01"), "through_trade_estimate"), ("high", D("0.002"), "same_price")],
        )
