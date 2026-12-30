"""Managed paper exits share inventory, while the stop follows the actual position."""

from decimal import Decimal as D
from unittest import TestCase

from fly.store import _pack, _unpack
from fly.strategies import STRATEGIES
from tests.test_ai_exit import request
from tests.test_controls import send
from tests.test_exit_policy import trade
from tests.test_managed_protection import book, enter, flat, market


class ManagedScaleOutTests(TestCase):
    def maker_target(self, latency=0):
        s = flat(initial_cash="1000000", order_latency_ms=latency)
        s, _ = enter(s, qty="1", risk="3000")
        if latency:
            s, _ = send(s, "Clock", {}, delta=latency)
        s, _ = send(
            s,
            "Book",
            dict(book_id="visible", bids=[["100100", "2"]], asks=[["100101", "1"], ["102000", "1"]]),
        )
        s, _ = request(s, "REDUCE", execution="ALO", qty="0.5", limit_px="101000", rest_ttl_ms=60000)
        if latency:
            s, _ = send(s, "Clock", {}, delta=latency)
        self.assertEqual(s.live()[0].status, "RESTING")
        return s

    def test_position_stop_tracks_maker_only_as_it_fills(self):
        for amount in ("0", "0.2", "0.5"):
            with self.subTest(filled=amount):
                s = self.maker_target()
                if D(amount):
                    s, _ = trade(s, "BUY", "101001", amount)
                remaining = 1 - D(amount)
                self.assertEqual(s.account.qty, remaining)
                self.assertEqual(s.plan.stop, 99000)
                s = book(s, 98999, 99001, size="2")
                s, _ = send(s, "Mark", dict(mark="99000"))
                self.assertEqual(s.account.qty, 0)
                self.assertEqual(s.fills[-1]["qty"], remaining)
                self.assertEqual(s.orders[s.fills[-1]["order_id"]].origin, "GUARD")

    def test_maker_partial_then_profitable_taker_preserves_open_target_and_stop(self):
        s = self.maker_target()
        (target,) = s.live()
        s, _ = trade(s, "BUY", "101001", "0.2")
        self.assertEqual(s.account.qty, D("0.8"))
        s = market(s, 100500)
        s, _ = request(
            s, "REDUCE", execution="IOC", qty="0.3", limit_px="100499", release_reductions=True
        )
        self.assertGreater(s.account.realized, 0)
        self.assertEqual([(o.order_id, o.remaining) for o in s.live()], [(target.order_id, D("0.3"))])
        self.assert_stop_exits_remainder(s, False)

    def test_delayed_trim_counts_maker_fills_toward_request_and_retains_stop(self):
        for maker_fill in ("0.2", "0.5"):
            with self.subTest(maker_fill=maker_fill):
                s = self.maker_target(latency=100)
                s, _ = request(
                    s, "REDUCE", execution="IOC", qty="0.5", limit_px="100000", release_reductions=True
                )
                s = _unpack(_pack(s))
                s, _ = trade(s, "BUY", "101001", maker_fill)
                s = book(s, 100100, 100101)
                s, _ = send(s, "Clock", {}, delta=100)
                self.assertEqual(sum(f["qty"] for f in s.fills[1:]), D("0.5"))
                self.assert_stop_exits_remainder(s, False)

    def test_unfilled_trim_does_not_displace_existing_targets(self):
        s = self.maker_target()
        (target,) = s.live()
        s, _ = request(
            s, "REDUCE", execution="IOC", qty="0.7", limit_px="100200", release_reductions=True
        )
        self.assertEqual(s.live(), [target])
        self.assertEqual(s.account.qty, 1)
        self.assertEqual(s.plan.stop, 99000)

    def test_ladder_reserves_unfilled_quantity_across_all_orders(self):
        for style in STRATEGIES:
            with self.subTest(style=style):
                # Scale the fixture equity and depth, leaving the preset's risk limits intact.
                s = book(flat(style=style, initial_cash="1000000"), 99999, 100000, size="4")
                s, _ = enter(s, qty="2", risk="3000")
                self.assertEqual(s.account.qty, 2)
                legs = [
                    dict(
                        intent_id=str(px),
                        qty="0.5",
                        limit_px=str(px),
                        execution="ALO",
                        rest_ttl_ms=60000,
                    )
                    for px in (101000, 102000, 103000)
                ]
                s, rows = request(s, "REDUCE", plan_id=s.plan.plan_id, batch_id="ladder", legs=legs)
                self.assertEqual(rows[0]["reason"], "OK")
                self.assertEqual(len(s.live()), 3)
                fourth = dict(limit_px="104000", execution="ALO", rest_ttl_ms=60000)
                s, rows = request(s, "REDUCE", qty="0.50001", **fourth)
                self.assertEqual(rows[0]["reason"], "REDUCE_LIMIT")
                self.assertEqual(rows[0]["available"], D("0.5"))
                s, _ = request(s, "REDUCE", qty="0.5", **fourth)
                self.assertEqual(len(s.live()), 4)
                self.assertEqual(sum(o.remaining for o in s.live()), s.account.qty)
                self.assertEqual(s.plan.stop, 99000)

    def assert_stop_exits_remainder(self, s, short):
        stop = 101000 if short else 99000
        self.assertEqual(s.account.qty, D("-0.5") if short else D("0.5"))
        self.assertEqual(s.plan.stop, stop)
        self.assertEqual(s.plan.protection_version, 1)
        s = book(s, stop - 1, stop + 1)
        s, rows = send(s, "Mark", dict(mark=str(stop)))
        self.assertEqual(sum(row["kind"] == "STOP_TRIGGERED" for row in rows), 1)
        if s.config.order_latency_ms:
            s, _ = send(s, "Clock", {}, delta=s.config.order_latency_ms)
        self.assertEqual(s.account.qty, 0)
        s, _ = send(s, "Clock", {}, delta=s.config.cancel_latency_ms + 1)
        self.assertFalse(s.live())
        self.assertEqual([r["reason"] for r in s.rounds], ["STOP"])
        self.assertEqual(s.fills[0]["qty"], 1)
        self.assertEqual(sum(f["qty"] for f in s.fills[1:-1]), D("0.5"))
        self.assertEqual(s.fills[-1]["qty"], D("0.5"))
        self.assertEqual(s.orders[s.fills[-1]["order_id"]].origin, "GUARD")

    def test_single_stop_tracks_long_and_short_after_profit_or_loss_trim(self):
        for short in (False, True):
            for price in (99500, 100500):
                with self.subTest(short=short, price=price):
                    s, _ = enter(flat(short, initial_cash="1000000"), short, qty="1", risk="3000")
                    s = market(s, price, short=short)
                    limit = price + 1 if short else price - 1
                    s, _ = request(
                        s, "REDUCE", execution="IOC", qty="0.5", limit_px=str(limit),
                        release_reductions=True,
                    )
                    expected = D(limit - 100000) * D("-0.5" if short else "0.5")
                    self.assertEqual(s.account.realized, expected)
                    self.assert_stop_exits_remainder(s, short)

    def test_full_take_profit_does_not_block_immediate_loss_trim(self):
        s = book(flat(initial_cash="1000000"), 99999, 100000, size="4")
        s, _ = request(
            s,
            "OPEN",
            direction="LONG",
            execution="IOC",
            qty="1",
            limit_px="100000",
            plan=dict(
                stop_mark_px="99000",
                risk_usd="3000",
                allow_adverse_add=False,
                max_added_qty="0",
                take_profit=dict(limit_px="103000", rest_ttl_ms=60000),
            ),
        )
        (target,) = s.live()
        self.assertEqual((target.origin, target.remaining), ("TP", D(1)))
        s = market(s, 99500)
        trim = dict(execution="IOC", qty="0.5", limit_px="99499")
        # The engine must accept a normal market trim without any hidden opt-in.
        s, rows = request(s, "REDUCE", **trim)
        self.assertTrue(any(row["kind"] == "APPROVED" for row in rows), rows)
        self.assertLess(s.account.realized, 0)
        self.assertEqual(s.orders[target.order_id].status, "CANCEL_PENDING")
        # The stop is live even before the old target's cancel is acknowledged.
        self.assert_stop_exits_remainder(s, False)
        s, _ = send(s, "Clock", {}, delta=s.config.cancel_latency_ms)
        (resized,) = s.live()
        self.assertNotEqual(resized.order_id, target.order_id)
        self.assertEqual((resized.origin, resized.remaining), ("TP", D("0.5")))
        self.assertEqual(resized.limit_px, target.limit_px)
        self.assertEqual(resized.valid_until_ms, target.valid_until_ms)
        self.assert_stop_exits_remainder(s, False)
