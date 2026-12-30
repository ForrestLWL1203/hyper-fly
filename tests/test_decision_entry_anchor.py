"""The spacing reference is an executed entry in this round, never a quote."""

from unittest import TestCase

from fly.decision.ledger import project
from fly.store import _pack, _unpack
from tests.test_ai_exit import open_position, request
from tests.test_controls import send
from tests.test_managed_intents import clock, lines, opened, resting, sell
from tests.test_managed_protection import book, enter, flat, market


class EntryAnchorTests(TestCase):
    def test_unfilled_order_does_not_move_the_opening_anchor(self):
        state, _ = resting(opened(), px=84499)
        text = lines(state)
        self.assertIn("末档申报标记84500 0ms前 已成0/0.003 BTC", text)
        self.assertIn("上笔开仓成交85000 3ms前 标记较成交-58.82bp", text)
        self.assertNotIn("上笔加仓成交", text)

    def test_same_sweep_uses_the_last_fill_even_after_acknowledgement_and_restart(self):
        legs = [
            dict(intent_id=str(px), execution="ALO", qty="0.001", limit_px=str(px), rest_ttl_ms=200)
            for px in (84490, 84470)
        ]
        state = book(opened(), 84460, 84501)
        state, _ = request(state, "ADD", plan_id="open", batch_id="pair", legs=legs)
        state = sell(state, "0.002", 84469)
        state, _ = send(state, "Mark", dict(mark="84450"))
        self.assertEqual(state.fills[-1]["time_ms"], state.fills[-2]["time_ms"])
        view = project(_unpack(_pack(state)), [])
        self.assertFalse(view["changes"])
        text = "\n".join(view["lines"])
        self.assertIn("末档申报标记84500", text)
        self.assertIn("上笔加仓成交84470 1ms前 标记较成交-2.37bp", text)
        self.assertNotIn("至今标记变动", text)

    def test_partial_fill_persists_through_reduction_and_stale_mark(self):
        state, _ = resting(opened())
        state = market(sell(state, "0.001"), 84400)
        state, _ = request(state, "REDUCE", execution="IOC", qty="0.001", limit_px="84399")
        self.assertEqual(state.fills[-1]["side"], -1)
        self.assertIn("上笔加仓成交84500 3ms前 标记较成交-11.83bp", lines(state))
        stale = clock(state, 4_500_000)
        self.assertIn("上笔加仓成交84500 1小时15分钟前", lines(stale))
        self.assertNotIn("标记较成交", lines(stale))
        fresh, _ = send(stale, "Mark", dict(mark="84500"))
        self.assertIn("上笔加仓成交84500 1小时15分钟前 标记较成交0bp", lines(fresh))

    def test_short_uses_price_direction_and_flat_or_legacy_sends_no_anchor(self):
        state, _ = enter(flat(short=True), short=True)
        state = market(state, 100150, short=True)
        self.assertIn("上笔开仓成交100000 2ms前 标记较成交+15bp", lines(state))
        state, _ = request(state, "CLOSE", execution="IOC", qty="0.05", limit_px="100151")
        self.assertFalse(state.account.qty)
        self.assertNotIn("上笔开仓成交", lines(state))
        self.assertNotIn("上笔开仓成交", lines(open_position()))
