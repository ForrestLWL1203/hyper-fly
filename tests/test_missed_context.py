"""Missed IOC receipts are evidence for one review, never fresh authority."""

from copy import copy

from fly.decision.missed_entry import missed_entry_line
from fly.decision.wire import decode
from tests.market.test_paper import T, book, mark
from tests.test_conditional_session import tick
from tests.test_decision_order_plan import PLAN
from tests.test_decision_protocol import raw, reply
from tests.test_entry_attention import _EntrySession


class MissedContextTests(_EntrySession):
    strategy = "aggressive"

    def open(self, **fields):
        self.feed(*tick(0, 48000))
        self.actor.pulse(T + 1)
        self.worker.answer("OPEN", **(dict(
            plan=dict(PLAN, take_profit=dict(limit_px="48745")),
            why="突破前高", invalid_if="退回整理区", limit_px="48001",
            leverage=2, basis_tf="1h", horizon_min=120,
        ) | fields))
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        self.assertEqual(self.actor.log["result"]["outcome"], "APPROVED")

    def miss(self, **fields):
        self.open(**fields)
        self.feed(mark(50, "48004"), book(50, "48003", "48005"))
        self.actor.pulse(T + 111)
        self.assertEqual(len(self.worker.requests), 1)
        self.feed(book(112, "48003", "48005"))
        self.actor.pulse(T + 113)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["ENTRY_MISSED"])

    def body(self):
        return self.worker.requests[-1]["messages"][-1]["content"]

    def finish(self, ms):
        self.actor.close(T + ms)
        self.assertTrue(self.db.verify())

    def test_original_terms_survive_miss_but_do_not_arm_an_order_or_follow_wait(self):
        self.miss()
        frame = self.actor.pending.ticket.frame.facts
        self.assertIsNone(frame["opening"])
        self.assertIsNone(frame["plan_id"])
        self.assertFalse(frame["held"])
        for text in ("授权已结束", "多2× 0.01BTC", "买入上限48001", "原标记止损47500",
                     "原止盈48745", '"why":"突破前高"', '"invalid_if":"退回整理区"',
                     '"horizon_min":120', '"basis_tf":"1h"', "勿仅因漏单追价"):
            self.assertIn(text, self.body())
        self.assertNotIn(self.actor.recorder._opening["plan_id"], self.body())
        self.worker.answer("WAIT", next_min=15)
        self.actor.pulse(T + 120)
        self.actor.pulse(T + 121)
        self.feed(*tick(900110, 48000))
        self.actor.pulse(T + 900121)
        self.assertEqual(len(self.worker.requests), 2)  # no new candidate, timer floor is 30 minutes
        self.feed(*tick(1800110, 48000))
        self.actor.pulse(T + 1800121)
        self.assertEqual(len(self.worker.requests), 3)
        self.assertNotIn("retry", self.worker.requests[-1]["idle_wait"])
        self.assertNotIn("未成交原案", self.body())
        self.assertNotIn("退回整理区", self.body())
        self.assertFalse(self.db.state.fills or self.db.state.live())
        self.assertEqual(len(self.db.state.orders), 1)
        self.finish(1800122)

    def test_short_trigger_and_ladder_keep_actual_path_and_bounded_target_summary(self):
        targets = [dict(qty="0.002", limit_px=str(47800 - i * 100)) for i in range(4)]
        self.open(
            direction="SHORT", leverage=3, limit_px="48040",
            why="冲高回落", invalid_if="重新突破",
            trigger=dict(operator=">=", value="48100", then=["48050"], ttl_ms=60000),
            plan=dict(PLAN, stop_mark_px="48500", take_profits=targets),
        )
        self.feed(*tick(20, 48100), *tick(40, 48050), book(50, "48035", "48037"))
        self.actor.pulse(T + 141)
        for text in ("空3×", "卖出下限48040", "已触发≥$48100→≤$48050", "原标记止损48500",
                     "原止盈4档共0.008BTC@47500–47800", "冲高回落", "重新突破"):
            self.assertIn(text, self.body())
        self.finish(142)

    def test_unacknowledged_miss_requires_same_plan_configuration_and_fresh_receipt(self):
        self.miss()
        opening = self.actor.recorder.to_dict()["opening"]
        event, = self.actor.log["wake"]["observations"]
        request = dict(observations=[], unconfirmed=[event])
        state = copy(self.db.state)
        self.assertIn("退回整理区", missed_entry_line(state, opening, request))
        other = dict(opening, plan_id="unrelated")
        self.assertIsNone(missed_entry_line(state, other, request))
        state.config_version += 1
        self.assertIsNone(missed_entry_line(state, opening, request))
        state = copy(self.db.state)
        state.now += 900000
        self.assertIsNone(missed_entry_line(state, opening, request))
        self.finish(114)

    def test_partial_fill_keeps_position_management_and_original_protection(self):
        self.open(plan=PLAN)
        self.feed(book(50, "47999", "48001", sell_qty="0.004"))
        self.actor.pulse(T + 111)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["ENTRY_RESULT"])
        self.assertIn("原开仓依据", self.body())
        self.assertNotIn("未成交原案", self.body())
        self.assertEqual(self.db.state.plan.stop, 47500)
        self.finish(112)

    def test_same_direction_retries_use_original_leverage_and_plan_but_fresh_limit(self):
        self.miss(leverage=10)
        first, = self.db.state.orders.values()
        item = self.worker.requests[-1]
        self.assertEqual(item["idle_wait"]["retry"], {"direction": "LONG", "leverage": 10})
        self.assertIn("锁定原杠杆10×", self.body())
        proposal = reply(0, "OPEN", id=item["id"], plan=PLAN)["reply"]
        del proposal["leverage"]
        self.assertEqual(decode(raw(proposal), item)["leverage"], 10)
        self.worker.answer("OPEN", plan=PLAN, limit_px="48009", leverage=2)
        self.actor.pulse(T + 120)
        self.actor.pulse(T + 121)
        self.assertEqual(self.actor.log["result"]["notes"]["retry_leverage"], dict(proposed=2, locked=10))
        retry, = self.db.state.live()
        self.assertNotEqual(retry.order_id, first.order_id)
        self.assertEqual((retry.plan_id, retry.leverage, retry.limit_px), (first.plan_id, 10, 48009))
        self.actor.pulse(T + 221)
        self.assertEqual(len(self.db.state.fills), 1)
        self.assertEqual(self.db.state.effective_leverage, 10)
        self.assertIn("本回合10×", self.body())
        self.assertEqual(self.actor.log["wake"]["reasons"], ["ENTRY_RESULT"])
        self.finish(222)

    def test_reversal_has_its_own_leverage(self):
        self.miss(leverage=10)
        first, = self.db.state.orders.values()
        self.worker.answer("OPEN", direction="SHORT", leverage=2,
                           plan=dict(PLAN, stop_mark_px="48500"), limit_px="48000")
        self.actor.pulse(T + 120)
        self.actor.pulse(T + 221)
        self.assertNotEqual(self.db.state.plan.plan_id, first.plan_id)
        self.assertEqual(self.db.state.effective_leverage, 2)
        self.finish(222)
