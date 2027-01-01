"""One model-selected entry with attached TP levels, exercised through the paper actor."""

from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.runtime.session import LiveSession
from fly.store import Store
from fly.strategies import payload
from fly.wake import WakeScheduler
from tests.market.test_paper import T, book, mark, stream, trade
from tests.test_decision_checkpoint import restart
from tests.test_decision_order_plan import PLAN, maker
from tests.test_runtime_session import Controlled


TP = dict(lo="49000", hi="49090", qty="0.01", count=4)


class RangeEntryFlowTests(TestCase):
    def setUp(self):
        path = Path(self.enterContext(TemporaryDirectory())) / "paper.sqlite"
        self.db = self.enterContext(Store(path, compact=True))
        self.worker = Controlled(self.db)
        self.actor = LiveSession(self.db, self.worker, start_ms=T, payload=payload("aggressive"))

    def feed(self, *observations):
        for row in stream(*observations):
            self.actor.add(row)

    def pulse(self, *times):
        for at in times:
            self.actor.pulse(T + at)

    def held_target(self, *, watch=True):
        self.feed(mark(0), book(0))
        self.pulse(1)
        self.worker.answer("OPEN", plan=dict(PLAN, take_profit=dict(limit_px="49000")))
        self.pulse(10, 111, 211)
        self.assertEqual(len(self.worker.requests), 2)
        if watch:
            self.worker.answer("WAIT", held=True, next_min=10,
                               watch=[dict(metric="mark", operator=">=", value="48985")])
        else:
            self.worker.answer("WAIT", held=True, next_min=3)
        self.pulse(220, 221)
        if watch:
            self.assertEqual(self.actor.log["result"]["notes"]["watch_skipped"], {"take_profit": 1})
            self.assertFalse(self.actor.watch.conditions)
            self.assertIn("定时复核时决定是否调整止盈", self.worker.requests[-1]["messages"][-1]["content"])
        for at in range(3_000, 180_001, 3_000):
            self.feed(book(at), mark(at))
        self.pulse(180221)

    def test_only_target_fill_calls_model_and_memory_survives_a_wait(self):
        self.held_target()
        self.feed(mark(181000, "48985"), book(181000, "48984", "48986"))
        self.pulse(181001)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 600220)
        self.actor.scheduler = restart(self.actor.scheduler)
        buy = trade(184000, "tp", "2", "49001")
        buy[2]["side"] = "BUY"
        self.feed(book(183999, "48999", "49001"), mark(184000, "49000"), buy)
        self.pulse(184001)
        self.assertFalse(self.db.state.account.qty)
        self.assertEqual(self.actor.log["deferred"]["reasons"], ["ALO_FILLED"])
        self.feed(book(184002, "48999", "49001"))
        self.pulse(184003)
        self.assertEqual(len(self.worker.requests), 3)
        self.assertFalse(self.worker.cancelled)
        self.assertNotIn("watch", self.actor.log["wake"]["reasons"])
        self.worker.answer("WAIT", next_min=30)
        self.pulse(184010, 184011)
        for at in range(187000, 1984001, 3000):
            self.feed(mark(at, "49000"), book(at, "48999", "49001"))
        self.pulse(1984011)
        self.assertEqual(len(self.worker.requests), 4)
        for request in self.worker.requests[-2:]:
            line = request["messages"][-1]["content"]
            self.assertIn("上轮多仓止盈", line)
            self.assertIn("48001→49000", line)
            self.assertIn("全程手续费", line)
            self.assertIn("账本净", line)
        self.assertTrue(self.db.verify())

    def test_unfilled_target_approach_and_retreat_wait_for_scheduled_review(self):
        self.held_target()
        self.feed(mark(181000, "48985"), book(181000, "48999", "49001"))
        self.pulse(181001)
        scheduler = restart(self.actor.scheduler)
        urgent = scheduler.observe(self.db.state, [], external=[dict(reason="CALENDAR")])
        self.assertEqual(urgent["reasons"], ["CALENDAR"])
        self.actor.scheduler = restart(self.actor.scheduler)
        # Two distinct retreating books used to trigger ALO_NEAR_MISS.
        self.feed(book(181100, "48940", "48942"), book(181200, "48939", "48941"))
        for at in range(184000, 600001, 3000):
            self.feed(mark(at, "48986"), book(at, "48984", "48986"))
        self.pulse(600219)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 600220)
        self.assertEqual(self.db.state.live()[0].status, "RESTING")
        self.pulse(600221)
        self.assertEqual(len(self.worker.requests), 3)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["SCHEDULED"])
        self.assertTrue(self.db.verify())

    def test_final_target_waits_for_remaining_add_cancel_receipt_across_restart(self):
        self.feed(mark(0), book(0))
        self.pulse(1)
        self.worker.answer("OPEN", plan=dict(PLAN, take_profit=dict(limit_px="49000")))
        self.pulse(10, 111, 211)
        self.worker.answer("ADD", held=True, **maker(47800))
        self.pulse(220, 321)
        self.assertEqual(len(self.db.state.live()), 2)
        buy = trade(400, "tp", "2", "49001")
        buy[2]["side"] = "BUY"
        self.feed(book(399, "48999", "49001"), mark(400, "49000"), buy, book(401, "48999", "49001"))
        self.pulse(401, 402)
        self.assertFalse(self.db.state.account.qty)
        self.assertEqual(self.db.state.live()[0].status, "CANCEL_PENDING")
        self.assertEqual(len(self.worker.requests), 2)
        self.actor.scheduler = restart(self.actor.scheduler)
        self.pulse(431, 550)
        self.assertFalse(self.db.state.plan or self.db.state.live())
        self.assertEqual(len(self.worker.requests), 3)
        self.assertFalse(self.worker.cancelled)
        self.assertIn("上轮多仓止盈", self.worker.requests[-1]["messages"][-1]["content"])
        self.assertIn("OPEN", self.worker.requests[-1]["actions"])
        self.assertTrue(self.db.verify())

    def test_second_unchanged_scheduled_hold_uses_longer_timer(self):
        self.held_target(watch=False)
        self.assertEqual(len(self.worker.requests), 3)
        self.worker.answer("WAIT", held=True, next_min=3)
        self.pulse(180230, 180231)
        self.assertEqual(self.actor.log["result"]["next_min"], 10)
        self.assertEqual(self.actor.log["result"]["notes"]["requested_minutes"], 3)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 780230)
        self.assertEqual(self.db.state.plan.stop, 47500)
        self.assertTrue(self.db.verify())

    def test_target_filter_keeps_independent_conditions_and_ignores_inactive_targets(self):
        self.held_target()
        state = replace(self.db.state, now=T + 181000)
        target, = state.live()
        hit = dict(watch_id="near", reason="watch", venue="hl", metric="mark",
                   operator=">=", observed="48985", threshold="48985", recv_ms=state.now)
        for updates, order in (
            ({"operator": "<="}, target),
            ({"metric": "spread_bps"}, target),
            ({"threshold": "48900"}, target),
            ({}, replace(target, reason="QUEUE_PAUSED")),
            ({}, replace(target, status="CANCEL_PENDING")),
            ({}, replace(target, origin="AI", limit_px=D("47999"))),
        ):
            scheduler = restart(self.actor.scheduler)
            current = replace(state, orders={**state.orders, order.order_id: order})
            result = scheduler.observe(current, [], conditions=[dict(hit, **updates)])
            self.assertEqual(result["reasons"], ["watch"])

    def test_target_hits_filtered_on_restart_price_overshoot_and_mixed_watches(self):
        self.held_target()
        state = replace(self.db.state, now=T + 181000)
        target, = state.live()
        hit = dict(watch_id="near", reason="watch", venue="hl", metric="mark",
                   operator=">=", observed="49100", threshold="48985", recv_ms=state.now)
        checkpoint = self.actor.scheduler.to_dict()
        checkpoint["conditions"] = [["decision", hit]]
        old = WakeScheduler.from_dict(dict(checkpoint, target_due=state.now + 15000))
        self.assertFalse(old.to_dict()["conditions"])
        self.assertEqual(old.next_due_ms, T + 600220)
        for order in (target, replace(target, origin="TP_LADDER", qty=D("0.005")),
                      replace(target, origin="REPLACE"), replace(target, origin="AI"),
                      replace(target, status="PARTIAL", filled=D("0.002"))):
            scheduler = WakeScheduler.from_dict(checkpoint)
            current = replace(state, orders={**state.orders, order.order_id: order})
            self.assertIsNone(scheduler.observe(current, []))
            self.assertEqual(scheduler.next_due_ms, T + 600220)
            self.assertFalse(scheduler.to_dict()["conditions"])
        independent = dict(hit, watch_id="other", metric="spread_bps", threshold="2")
        result = restart(self.actor.scheduler).observe(state, [], conditions=[hit, independent])
        self.assertEqual(result["observations"], [independent])

    def test_short_target_ignores_falling_prices_but_keeps_adverse_wake(self):
        self.held_target()
        state = self.db.state
        order, = state.live()
        short = replace(order, limit_px=D("47000"), side=1)
        state = replace(state, now=T + 181000, account=replace(state.account, qty=-state.account.qty),
                        plan=replace(state.plan, side=-1), orders={order.order_id: short})
        hit = dict(watch_id="near", reason="watch", venue="hl", metric="mid",
                   operator="<=", observed="47010", threshold="47010", recv_ms=state.now)
        scheduler = restart(self.actor.scheduler)
        self.assertIsNone(scheduler.observe(state, [], conditions=[hit]))
        self.assertEqual(scheduler.next_due_ms, T + 600220)
        adverse = dict(hit, operator=">=", threshold="48100", observed="48101")
        self.assertEqual(scheduler.observe(state, [], conditions=[adverse])["observations"], [adverse])

    def test_unknown_or_invalid_plan_never_extends_the_management_timer(self):
        self.held_target(watch=False)
        self.worker.answer("WAIT", held=True, next_min=3, plan_state="unknown")
        self.pulse(180230, 180231)
        self.assertEqual(self.actor.log["result"]["next_min"], 3)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 360230)

    def ioc(self):
        self.feed(mark(0), book(0))
        self.pulse(1)
        self.worker.answer("OPEN", plan=dict(PLAN, take_profits=dict(TP, count=17)), next_min=15)
        self.pulse(10, 111)
        self.assertEqual(self.db.state.plan.stop, 47500)
        self.assertEqual(len(self.db.state.live()), 17)
        self.assertEqual(len(self.worker.requests), 1)

    def test_delayed_model_sees_settled_targets_once(self):
        self.ioc()
        self.pulse(211)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["ENTRY_RESULT"])
        self.assertTrue(all(o.status == "RESTING" for o in self.db.state.live()))
        self.worker.answer("WAIT", held=True)
        self.pulse(1100, 1101, 2200)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertFalse(self.worker.cancelled)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 301100)
        self.assertTrue(self.db.verify())

    def test_missing_receipt_deadline_does_not_slide(self):
        self.ioc()
        # Model a delayed ACK by keeping the same in-flight inventory.
        state = self.db.state
        scheduler = restart(self.actor.scheduler)
        for delay in (40, 999):
            self.assertIsNone(scheduler.observe(replace(state, now=state.now + delay), []))
            self.assertEqual(scheduler.next_due_ms, state.now + 1000)
        wake = scheduler.observe(replace(state, now=state.now + 1000), [])
        self.assertEqual(wake["reasons"], ["ENTRY_RESULT"])
        self.assertEqual(wake["observations"][0]["at_ms"], state.now)
        self.assertIsNone(scheduler.next_due_ms)

    def test_legacy_round_keeps_original_wake_timing(self):
        self.ioc()
        state = self.db.state
        legacy = replace(state, plan=replace(state.plan, position_policy=3))
        entry, = [o for o in legacy.orders.values() if o.action == "OPEN"]
        scheduler = WakeScheduler()
        wake = scheduler.observe(legacy, [dict(kind="ORDER_END", time_ms=state.now, order_id=entry.order_id)])
        self.assertEqual(wake["reasons"], ["ENTRY_RESULT"])
        self.assertNotIn("entry", scheduler.to_dict())

    def test_market_jump_does_not_preempt_inflight_target_receipts(self):
        self.ioc()
        self.feed(mark(130, "48600"), book(130, "48599", "48601"))
        self.pulse(131)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertTrue(self.actor.scheduler.fill_review_pending)
        self.pulse(211)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["ENTRY_RESULT"])
        self.assertTrue(all(o.status == "RESTING" for o in self.db.state.live()))
        self.assertEqual(len(self.worker.requests), 2)
        self.assertFalse(self.worker.cancelled)

    def test_stop_preempts_pending_entry_review(self):
        self.ioc()
        self.feed(mark(130, "47499"))
        self.pulse(131)
        self.assertEqual(self.db.state.plan.exit_reason, "STOP")
        self.assertEqual(len(self.worker.requests), 1)
        self.pulse(231, 1200)
        self.assertFalse(self.db.state.account.qty or self.db.state.live())
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["STOP_RESULT"])
        self.assertTrue(self.db.verify())

    def test_late_prefill_reply_cannot_force_a_second_request_before_target_ack(self):
        self.feed(mark(0), book(0))
        self.pulse(1)
        self.worker.answer("OPEN", plan=dict(PLAN, take_profits=TP), execution="ALO",
                           limit_px="48000", rest_ttl_ms=90000)
        self.pulse(10, 111)
        # An unfilled order approached its limit and then moved away twice.
        # This is still an order review even with price interrupts disabled.
        self.feed(book(115), book(120, "48059", "48061"), book(130, "48060", "48062"))
        self.pulse(131)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["ALO_NEAR_MISS"])
        self.feed(trade(200, "first", "0.01", "48000"), book(200, "48001", "48002"))
        self.pulse(201)
        self.assertEqual(self.actor.log["result"]["reason"], "STALE_REQUEST")
        self.worker.answer("WAIT")
        self.pulse(220, 221)
        self.assertEqual(len(self.worker.requests), 2)
        self.pulse(301)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["ALO_FILLED"])
        self.assertEqual(len(self.worker.requests), 3)
        self.assertEqual(len(self.worker.cancelled), 1)

    def test_complete_alo_waits_for_single_target_resize(self):
        self.feed(mark(0), book(0))
        self.pulse(1)
        plan = dict(PLAN, take_profit=dict(limit_px="49000"))
        self.worker.answer("OPEN", plan=plan, execution="ALO", limit_px="48000", rest_ttl_ms=90000)
        self.pulse(10, 111)
        self.feed(trade(200, "first", "0.004", "48000"), trade(320, "last", "0.006", "48000"))
        self.pulse(321)
        self.assertEqual(self.db.state.live()[0].status, "CANCEL_PENDING")
        self.actor.scheduler = restart(self.actor.scheduler)
        self.pulse(351)
        self.assertEqual(self.db.state.live()[0].status, "PENDING")
        self.assertEqual(len(self.worker.requests), 1)
        self.pulse(451)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["ALO_FILLED"])
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.db.state.live()[0].remaining, D("0.01"))

    def partial(self, qty, targets=TP):
        depth = book(0)
        depth[2]["asks"].append(["49500", "1"])
        self.feed(mark(0), depth)
        self.pulse(1)
        kinds = self.worker.requests[0]["range_plan"]["kinds"]
        self.assertIn("TP", kinds)
        self.assertNotIn("OPEN", kinds)
        self.worker.answer("OPEN", plan=dict(PLAN, take_profits=targets), next_min=15,
                           execution="GTC", limit_px="48000", rest_ttl_ms=90_000)
        self.pulse(10, 111)
        (entry,) = self.db.state.live()
        self.entry_id = entry.order_id
        self.assertEqual((entry.action, entry.status), ("OPEN", "RESTING"))
        self.assertEqual(self.db.state.account.qty, 0)
        self.assertFalse(any(t.get("allocated") for t in self.db.state.plan.ladder))
        self.feed(trade(200, "first", qty, "48000"))
        self.pulse(201)
        self.assertEqual(self.db.state.account.qty, D(qty))
        self.assertEqual(self.db.state.plan.stop, 47500)
        self.assertEqual(len(self.worker.requests), 1)

    def targets(self, *sizes):
        # Several fills can create distinct orders at one level. Compare
        # aggregate allocation and remaining quantity, not the order count.
        state = self.db.state
        expected = [D(q) for q in sizes] + [D(0)] * (4 - len(sizes))
        self.assertEqual([t.get("allocated", 0) for t in state.plan.ladder], expected)
        working = {}
        for order in state.live():
            if order.origin == "TP_LADDER":
                self.assertTrue(order.reduce_only)
                self.assertTrue(order.position_bound)
                self.assertNotIn("EXPIRY/" + order.order_id, state.timers)
                working[order.limit_px] = working.get(order.limit_px, 0) + order.remaining
        self.assertEqual(working, {49000 + i * 30: q for i, q in enumerate(expected) if q})
        self.assertLessEqual(sum(working.values()), state.account.qty)

    def until_cancel(self, targets=TP):
        self.partial("0.004", targets)
        for at in range(2_000, 30_001, 2_000):
            self.feed(book(at), mark(at))
        # The last passive fill cannot reset the first-fill timer. Its new
        # attached targets will still be in flight at cancellation ACK.
        self.feed(trade(30_190, "second", "0.002", "48000"))
        self.pulse(30_201)
        state = self.db.state
        self.assertEqual(state.orders[self.entry_id].status, "CANCEL_PENDING")
        self.assertTrue(any(o.origin == "TP_LADDER" and o.status == "PENDING" for o in state.live()))
        self.assertEqual(len(self.worker.requests), 1)

    def topups(self):
        return [o for o in self.db.state.orders.values() if o.parent == self.entry_id]

    def entry_result(self, at, filled, taker):
        (result,) = [obs for _, row in self.db.decision_log()
                     for obs in row.get("wake", {}).get("observations", [])
                     if obs["reason"] == "ENTRY_RESULT"]
        self.assertEqual((result["order_id"], result["at_ms"]), (self.entry_id, T + at))
        self.assertEqual((D(result["filled"]), D(result["taker"])), (D(filled), D(taker)))
        self.assertTrue(self.db.verify())

    def test_pending_passive_targets_do_not_block_a_single_topup_of_confirmed_remainder(self):
        self.until_cancel()
        self.targets("0.0025", "0.0025", "0.001")
        self.feed(book(30_220))
        self.pulse(30_231)
        (child,) = self.topups()
        original = self.db.state.orders[self.entry_id]
        self.assertEqual((child.execution, child.status, child.intent_id),
                         ("IOC", "PENDING", original.intent_id))
        self.assertEqual(child.qty, original.canceled)
        self.assertEqual(child.qty, D("0.004"))
        self.assertEqual(len(self.worker.requests), 1)
        self.pulse(30_331)
        self.assertEqual(self.db.state.account.qty, D("0.010"))
        self.assertEqual(self.db.state.plan.added, 0)
        self.assertFalse(self.db.state.plan.adverse_intents)
        self.targets(*(["0.0025"] * 4))
        self.assertEqual(len(self.topups()), 1)
        self.assertEqual(len(self.worker.requests), 1)
        self.pulse(30_431)
        self.assertEqual(len(self.worker.requests), 2)
        self.entry_result(30_330, "0.010", "0.004")

    def test_partial_ioc_then_new_add_cannot_activate_unfilled_entry_targets(self):
        self.until_cancel()
        self.feed(book(30_220, sell_qty="0.001"))
        self.pulse(30_231, 30_331)
        (child,) = self.topups()
        self.assertEqual((child.filled, child.canceled), (D("0.001"), D("0.003")))
        self.targets("0.0025", "0.0025", "0.002")
        # ADD crosses the fourth TP's activation quantity, but has a new intent.
        self.feed(mark(30_340, "47990"), book(30_340, "47989", "47991"))
        self.pulse(30_431)
        self.worker.answer("ADD", held=True, qty="0.001", limit_px="47992")
        self.pulse(30_450, 30_561)
        state = self.db.state
        self.assertEqual(state.account.qty, D("0.008"))
        self.assertEqual(state.plan.added, D("0.001"))
        self.assertEqual(len(self.topups()), 1)
        self.targets("0.0025", "0.0025", "0.002")
        self.entry_result(30_330, "0.007", "0.001")

    def test_ninety_percent_during_cancel_suppresses_ioc_even_at_ack(self):
        self.until_cancel()
        self.feed(trade(30_230, "at-ack", "0.003", "48000"))
        self.pulse(30_231, 30_331)
        self.assertFalse(self.topups())
        self.assertEqual(self.db.state.account.qty, D("0.009"))
        self.targets("0.0025", "0.0025", "0.0025", "0.0015")
        self.entry_result(30_230, "0.009", "0")

    def test_ninety_percent_waits_for_target_ack_then_add_leaves_targets_unchanged(self):
        self.partial("0.009")
        self.pulse(231)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertFalse(self.topups())
        self.actor.scheduler = restart(self.actor.scheduler)
        self.pulse(301)
        self.assertEqual(len(self.worker.requests), 2)
        prompt = self.worker.requests[-1]["messages"][-1]["content"]
        self.assertIn("未分配部分不再激活", prompt)
        self.assertNotIn("仅按后续开仓实成依次激活", prompt)
        self.assertEqual(self.db.state.account.qty, D("0.009"))
        self.feed(mark(330, "47990"), book(330, "47989", "47991"))
        self.worker.answer("ADD", held=True, qty="0.001", limit_px="47992")
        self.pulse(340, 450)
        logs = [row for _, row in self.db.decision_log()]
        self.assertEqual([x["result"]["reason"] for x in logs if "result" in x],
                         ["OK", "OK"])
        self.assertEqual([x["wake"]["reasons"] for x in logs if "wake" in x][-1], ["ENTRY_RESULT"])
        self.assertEqual(self.db.state.account.qty, D("0.01"))
        self.assertEqual(self.db.state.plan.added, D("0.001"))
        self.targets("0.0025", "0.0025", "0.0025", "0.0015")
        self.entry_result(230, "0.009", "0")

    def test_crossing_pending_target_blocks_topup(self):
        self.until_cancel(dict(TP, lo="48005", hi="48035"))
        self.feed(book(30_220, "48020", "48021"))
        self.pulse(30_231, 30_331)
        self.assertFalse(self.topups())
        state = self.db.state
        self.assertEqual(state.account.qty, D("0.005"))
        self.assertEqual(state.orders[state.fills[-1]["order_id"]].origin, "TP_LADDER")
        self.assertEqual(state.fills[-1]["role"], "taker")
        self.entry_result(30_230, "0.006", "0")

    def test_executed_target_retires_entry_remainder_before_deadline(self):
        self.partial("0.004")
        self.targets("0.0025", "0.0015")
        self.feed((500, "trade", dict(tid="hit", px="49001", qty="0.001", side="BUY")), book(510))
        for at in range(2_000, 30_001, 2_000):
            self.feed(book(at), mark(at))
        self.pulse(30_451)
        state = self.db.state
        self.assertFalse(self.topups())
        self.assertEqual(state.orders[self.entry_id].reason, "IMMEDIATE_REDUCE")
        self.assertEqual(state.account.qty, D("0.003"))
        self.assertEqual(sum(o.remaining for o in state.live()), D("0.003"))
        self.assertEqual(state.plan.stop, 47500)
        self.entry_result(530, "0.004", "0")
