"""One model-selected entry with attached TP levels, exercised through the paper actor."""

from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.runtime.session import LiveSession
from fly.store import Store
from fly.strategies import payload
from tests.market.test_paper import T, book, mark, stream, trade
from tests.test_decision_order_plan import PLAN
from tests.test_runtime_session import Controlled


TP = dict(lo="49000", hi="49090", qty="0.01", count=4, rest_ttl_ms=90_000)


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
                self.assertEqual(order.valid_until_ms, T + 200 + TP["rest_ttl_ms"])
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
        self.worker.answer("ADD", held=True, qty="0.001", limit_px="47992")
        self.pulse(30_350, 30_500)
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

    def test_target_ack_supersedes_old_reply_then_fresh_add_leaves_targets_unchanged(self):
        self.partial("0.009")
        self.pulse(231)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertFalse(self.topups())
        prompt = self.worker.requests[-1]["messages"][-1]["content"]
        self.assertIn("未分配部分不再激活", prompt)
        self.assertNotIn("仅按后续开仓实成依次激活", prompt)
        # A reply based on pending targets arrives after they started resting.
        self.worker.answer("ADD", held=True, qty="0.001", limit_px="48002")
        self.pulse(320, 321)
        self.assertEqual(len(self.worker.requests), 3)
        self.assertNotEqual(self.worker.requests[1]["id"], self.worker.requests[2]["id"])
        self.assertEqual(self.db.state.account.qty, D("0.009"))
        self.feed(mark(330, "47990"), book(330, "47989", "47991"))
        self.worker.answer("ADD", held=True, qty="0.001", limit_px="47992")
        self.pulse(340, 450)
        logs = [row for _, row in self.db.decision_log()]
        self.assertEqual([x["result"]["reason"] for x in logs if "result" in x],
                         ["OK", "STALE_REQUEST", "OK"])
        self.assertEqual([x["wake"]["reasons"] for x in logs if "wake" in x][-1], ["RECOVERY"])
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
