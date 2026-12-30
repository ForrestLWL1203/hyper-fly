import unittest
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D, localcontext

from fly.matching import make_book, match_ioc
from fly.precision import CONTEXT
from fly.wake.preview import chase_preview
from tests.support import events
from tests.test_ai_exit import open_position, request
from tests.test_controls import send
from tests.test_ioc import drive


class ChasePreviewTests(unittest.TestCase):
    def test_partial_buy_uses_only_remaining_depth_and_compares_equal_size(self):
        state, _ = drive(events("alo_expiry_ioc")[:5])
        state, _ = send(
            state,
            "Book",
            dict(
                book_id="thin",
                bids=[["84500", "1"]],
                asks=[["84501", "0.1"], ["84510", "0.004"], ["84530", "0.006"]],
            ),
            delta=6000,
        )
        match_ioc(state.book, 1, D(".1"), D("84501"))
        before = deepcopy(state)
        cost = chase_preview(state, "open")
        self.assertEqual(state, before)
        self.assertTrue(all(isinstance(x, str) for x in cost.values()))
        self.assertEqual(
            {k: D(v) for k, v in cost.items()},
            dict(
                fillable_btc=D(".010"),
                shortfall_btc=D(".004"),
                avg_px=D("84522"),
                adverse_bps=D("2.603550"),
                adverse_usd=D(".22"),
                taker_fee_usd=D(".380349"),
                extra_fee_usd=D(".253599"),
            ),
        )
        match_ioc(state.book, 1, D("1"), D("84530"))
        empty = chase_preview(state, "open")
        self.assertIsNone(empty["avg_px"])
        self.assertIsNone(empty["adverse_bps"])
        self.assertEqual(D(empty["shortfall_btc"]), D(".014"))

    def test_sell_protects_other_exit_reservations_and_preserves_improvement(self):
        state, _ = request(
            open_position(), "CLOSE", execution="ALO", qty="0.02", limit_px="85500", rest_ttl_ms=60000
        )
        (order,) = state.live()
        state.orders["other"] = replace(order, order_id="other", qty=D(".005"), status="CANCEL_PENDING")
        cost = chase_preview(state, order.order_id)
        self.assertEqual(D(cost["fillable_btc"]), D(".015"))
        self.assertEqual(D(cost["adverse_usd"]), D("7.515"))
        state.book = make_book("better", [["85510", "1"]], [["85511", "1"]])
        self.assertLess(D(chase_preview(state, order.order_id)["adverse_bps"]), 0)
        state.account.qty = D("-.02")
        self.assertIsNone(chase_preview(state, order.order_id))

    def test_unreliable_data_ineligible_order_and_pending_replacement(self):
        state, _ = drive(events("alo_expiry_ioc")[:4])
        self.assertIsNone(chase_preview(state, "missing"))
        for patch in (
            dict(mark_ms=-1),
            dict(book_ms=-1),
            dict(gaps={"Book"}),
            dict(plan=None),
            dict(frozen=True),
            dict(receipts={"open": {}}),
        ):
            with self.subTest(patch=patch):
                self.assertIsNone(chase_preview(replace(state, **patch), "open"))
        order = state.orders["open"]
        for patch in (
            dict(status="CANCEL_PENDING"),
            dict(status="PENDING"),
            dict(execution="IOC"),
            dict(plan_id="old"),
            dict(ttl=0),
        ):
            with self.subTest(patch=patch):
                state.orders["open"] = replace(order, **patch)
                self.assertIsNone(chase_preview(state, "open"))
        state.orders["open"] = order
        state.orders["child"] = replace(
            order, order_id="child", parent="open", status="PENDING", execution="IOC", origin="EXPIRY"
        )
        self.assertIsNone(chase_preview(state, "open"))

    def test_large_decimal_cost_is_independent_of_callers_precision(self):
        state, _ = drive(events("alo_expiry_ioc")[:4])
        huge = D("9999999999999999999")
        state.orders["open"].qty = huge
        state.book.asks = [(huge, huge)]
        with localcontext() as ctx:
            ctx.prec = 8
            cost = chase_preview(state, "open")
        self.assertEqual(D(cost["avg_px"]), huge)
        self.assertEqual(D(cost["fillable_btc"]), huge)
        with localcontext(CONTEXT):
            self.assertEqual(D(cost["taker_fee_usd"]), huge * huge * state.config.taker_rate)
