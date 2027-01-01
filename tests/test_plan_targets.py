"""Fill-driven exit quantities, order races and one-shot IOC targets."""
import json
from decimal import Decimal as D
from unittest import TestCase
from unittest.mock import patch

from fly import plan_targets as exits
from fly.engine import Reducer
from fly.ledger import apply_fill
from fly.matching import make_book
from fly.model import CURRENT_POSITION_POLICY
from fly.orders import Order, Plan
from fly.store import Store
from tests.market.test_paper import book
from tests.test_mandate import admitted, push
from tests.test_plan_cost import flat, proposal, target
from tests.test_planning import pullback


class PlanTargetTests(TestCase):
    def setup_round(self, *targets, short=False):
        s = flat()
        p = proposal(short) | dict(id="test-decision", targets=list(targets))
        s.plan = plan = Plan.open(dict(command_id="entry", position_policy=CURRENT_POSITION_POLICY,
                                       plan=dict(stop_mark_px=p["stop_mark_px"]),
                                       direction=p["direction"], leverage=p["leverage"]),
                                  s.config, s.account.cash)
        plan.position_policy = CURRENT_POSITION_POLICY
        plan.started_ms, plan.primary_intent = s.now, "entry"
        plan.mandate = dict(proposal=p, add_ids=["a", "b", "c"])
        self.s = s
        self.r = Reducer(s)
        self.revoked = []
        self.r.revoke_mandate = self.revoked.append
        return p

    def increase(self, quantity, intent="entry", action="OPEN"):
        s, qty = self.s, D(quantity)
        o = Order(intent, intent, intent, intent, "entry", action, s.plan.side, qty, s.mark,
                  "GTC", s.now + 1000, s.now)
        apply_fill(s.account, qty * o.side, s.mark, D(0))
        o.fill(qty)
        exits.on_fill(self.r, o, qty)
        exits.refresh(self.r)
        self.assertLessEqual(sum(o.remaining for o in s.live() if o.reduce_only), abs(s.account.qty))

    def levels(self):
        out = {}
        for o in self.s.live():
            if o.origin == "TP_LADDER":
                out[o.limit_px] = out.get(o.limit_px, D(0)) + o.remaining
        return out

    def test_fragmented_primary_completion_shared_and_dedicated(self):
        p = self.setup_round(target(50100, 5000, "GTC"), target(50300, 5000, "ALO"))
        p["adds"][0]["targets"] = "SHARED"
        p["adds"][1]["targets"] = [target(49900, execution="GTC")]
        self.increase(".01001")
        self.assertEqual(self.levels(), {50100: D(".005"), 50300: D(".00501")})
        self.increase(".02999", action="ADD")  # Same primary intent, not the first add.
        self.increase(".006", "a", "ADD")
        self.increase(".0025", "b", "ADD")
        self.increase(".0035", "b", "ADD")
        self.assertEqual(self.levels(), {50100: D(".023"), 50300: D(".023"), 49900: D(".006")})
        self.assertTrue(all(o.position_bound for o in self.s.live()))
        self.assertEqual({o.execution for o in self.s.live()}, {"GTC", "ALO"})
        self.assertFalse(self.revoked)
        self.assertEqual(json.loads(json.dumps(self.s.plan.mandate)), self.s.plan.mandate)

    def test_oscillating_middle_lot_never_double_reserves(self):
        self.setup_round(target(50100, 4000, "GTC"), target(50200, 2000, "GTC"),
                         target(50300, 4000, "GTC"))
        # At 2 lots the middle exit owns a lot. At 3 it would round back to zero.
        self.increase(".00002")
        self.increase(".00001")
        self.assertEqual(sum(self.levels().values()), D(".00003"))
        self.assertFalse(self.revoked)

    def test_defer_unaccepted_child_but_never_recreate_an_explicit_cancel(self):
        self.setup_round(target(50100, execution="GTC"))
        self.increase(".03")
        child, = self.s.live()
        exits.on_finish(self.r, child, "TRADE_GAP")
        child.cancel("TRADE_GAP")
        self.s.gaps.add("Trade")
        exits.refresh(self.r)
        self.assertFalse(self.s.live())
        self.s.gaps.clear()
        exits.refresh(self.r)
        replacement, = self.s.live()
        self.assertNotEqual(child.order_id, replacement.order_id)
        self.assertEqual(replacement.qty, D(".03"))
        exits.on_cancel(self.r, replacement, "REPLAN")
        exits.on_finish(self.r, replacement, "REPLAN")
        replacement.cancel("REPLAN")
        self.assertTrue(self.revoked)
        self.increase(".003", "a", "ADD")  # Fill racing the cancel.
        self.assertFalse(self.s.live())
        self.assertTrue(self.revoked)

    def test_filled_slice_stays_closed_when_an_add_races_the_exit(self):
        self.setup_round(target(50100, 5000, "GTC"), target(50300, 5000, "GTC"))
        self.increase(".04")
        child = next(o for o in self.s.live() if o.limit_px == 50100)
        child.fill(child.qty)
        apply_fill(self.s.account, -child.qty, child.limit_px, D(0))
        exits.on_fill(self.r, child, child.qty)
        self.increase(".006", "a", "ADD")
        self.assertEqual(self.levels(), {50300: D(".023")})
        self.assertTrue(self.revoked)

    def test_ioc_needs_executable_depth_attempts_once_and_respects_manual_trim(self):
        for short in (False, True):
            with self.subTest(short=short):
                price = 48700 if short else 50300
                self.setup_round(target(price), short=short)
                self.increase(".04")
                self.assertFalse(self.s.live())
                self.s.mark = D(price)
                exits.refresh(self.r)
                self.assertFalse(self.s.live())  # Mark is at target, book isn't.
                apply_fill(self.s.account, -self.s.plan.side * D(".01"), self.s.mark, D(0))
                best_bid = price - int(short)
                self.s.book = make_book("hit", [[str(best_bid), "1"]], [[str(best_bid + 1), "1"]])
                exits.refresh(self.r)
                child, = self.s.live()
                self.assertEqual((child.execution, child.qty), ("IOC", D(".03")))
                exits.on_finish(self.r, child, "IOC_REMAINDER")
                child.cancel("IOC_REMAINDER")
                exits.refresh(self.r)
                self.assertFalse(self.s.live())
                self.assertTrue(self.revoked)

    def test_stale_ioc_is_not_reissued_and_missing_quantity_is_reported(self):
        self.setup_round(target(50300))
        self.s.book = make_book("hit", [["50300", "1"]], [["50301", "1"]])
        self.increase(".04")
        child, = self.s.live()
        exits.on_finish(self.r, child, "STALE_BOOK")
        child.cancel("STALE_BOOK")
        exits.refresh(self.r)
        self.assertFalse(self.s.live())
        self.assertTrue(self.revoked)
        issue, = (e for e in self.r.log if e["kind"] == "TP_UNAVAILABLE")
        self.assertEqual((issue["qty"], issue["reason"]), (D(".04"), "STALE_BOOK"))

    def test_two_rejected_children_at_one_level_report_both_remainders(self):
        self.setup_round(target(50100, execution="ALO"))
        self.increase(".01")
        self.increase(".03")
        self.s.book = make_book("crossed", [["50100", "1"]], [["50101", "1"]])
        for o in self.s.live():
            self.r.arrive(o)
        self.assertFalse(self.s.live())
        missing = [e["qty"] for e in self.r.log if e["kind"] == "TP_UNAVAILABLE"]
        self.assertEqual(missing, [D(".01"), D(".03")])

    def test_placement_failure_records_uncovered_quantity_without_relaxing_stop(self):
        self.setup_round(target(50300, execution="GTC"))
        with patch.object(self.r, "review", side_effect=ValueError("ORDER_CAPACITY")):
            self.increase(".04")
        exits.refresh(self.r)
        self.assertFalse(self.s.live())
        self.assertTrue(self.revoked)
        issue, = (event for event in self.r.log if event["kind"] == "TP_UNAVAILABLE")
        self.assertEqual((issue["reason"], D(issue["qty"])), ("ORDER_CAPACITY", D(".04")))
        self.assertEqual(self.s.plan.stop, D("48300"))


class TargetIntegrationTests(TestCase):
    def start(self, p, *, compact=False):
        store, command = admitted(self, plan=p, compact=compact)
        push(store, "Command", command)
        push(store, delta=100)
        self.assertEqual(store.state.account.qty, D(".04"))
        return store

    def exit(self, store, action, qty):
        s = store.state
        command = dict(command_id="exit", decision_id="decision", snapshot_id="snapshot",
                       account_version=s.version, config_version=s.config_version,
                       valid_until_ms=s.now + 1000, position_policy=CURRENT_POSITION_POLICY,
                       execution="IOC", action=action, qty=qty, limit_px="49490")
        events = push(store, "Command", command)
        self.assertTrue(any(row["kind"] == "APPROVED" for row in events), events)
        return events

    def test_manual_target_withdrawal_cancels_increments_once_and_keeps_the_stop(self):
        store = self.start(pullback())
        push(store, delta=100)
        s = store.state
        order, = [o for o in s.live() if o.reduce_only]
        events = push(store, "Control", dict(action="MANUAL_CANCEL", plan_id=s.plan.plan_id,
                                             account_version=s.version, order_id=order.order_id))
        self.assertEqual([o.status for o in store.state.live()], ["CANCEL_PENDING"] * 4)
        events += push(store, delta=s.config.cancel_latency_ms)
        self.assertEqual(sum(e["kind"] == "MANDATE_REVOKED" for e in events), 1)
        self.assertFalse(store.state.live())
        self.assertEqual(store.state.account.qty, D(".04"))
        self.assertEqual(store.state.plan.stop, D(48300))
        self.assertTrue(store.verify())

    def test_partial_close_clips_full_cover_without_reposting(self):
        store = self.start(pullback())
        push(store, delta=100)
        parked, = [o for o in store.state.live() if o.reduce_only]
        push(store, "Book", book(1, "49499", "49500", buy_qty="0.01")[2])
        events = self.exit(store, "CLOSE", "0.04")
        events += push(store, delta=100)
        events += push(store, delta=250)
        self.assertEqual(sum(e["kind"] == "MANDATE_REVOKED" for e in events), 1)
        self.assertEqual(store.state.account.qty, D(".03"))
        remaining, = store.state.live()
        self.assertEqual((remaining.order_id, remaining.remaining), (parked.order_id, D(".03")))
        self.assertTrue(store.verify())

    def test_racing_maker_exit_counts_towards_a_market_trim(self):
        p = pullback(targets=[target(50100, 5000, "GTC"), target(50300, 5000, "GTC")])
        store = self.start(p)
        push(store, delta=100)
        parked = {o.limit_px: o.order_id for o in store.state.live() if o.reduce_only}
        push(store, "Book", book(1, "50099", "50101")[2])
        events = self.exit(store, "REDUCE", "0.01")
        events += push(store, "Trade", dict(coin="BTC", tid="race", block_time=store.state.now + 1,
                                             aggressor="BUY", qty="0.004", px="50100"))
        self.assertEqual(store.state.account.qty, D(".036"))
        events += push(store, "Book", book(2, "49499", "49500")[2])
        events += push(store, delta=100)
        events += push(store, delta=250)
        self.assertEqual(sum(e["kind"] == "MANDATE_REVOKED" for e in events), 1)
        self.assertEqual(store.state.account.qty, D(".03"))
        self.assertEqual(store.state.orders["exit"].filled, D(".006"))
        self.assertEqual({o.limit_px: o.order_id for o in store.state.live()}, parked)
        self.assertEqual({o.limit_px: o.remaining for o in store.state.live()},
                         {50100: D(".016"), 50300: D(".014")})
        self.assertTrue(store.verify())

    def test_once_only_ioc_after_checkpoint_and_partial_fill(self):
        p = pullback(targets=[target(50100, 5000), target(50300, 5000, "GTC")])
        store = self.start(p, compact=True)
        push(store, delta=100)
        self.assertEqual([o.qty for o in store.state.live() if o.reduce_only], [D(".02")])
        store.close()
        store = self.enterContext(Store(self.db_path, compact=True))
        push(store, "Book", book(1, "50100", "50101", buy_qty="0.008")[2])
        ioc, = [o for o in store.state.live() if o.reduce_only and o.execution == "IOC"]
        self.assertEqual(ioc.qty, D(".02"))
        records = push(store, delta=100)
        self.assertEqual(store.state.account.qty, D(".032"))
        self.assertTrue(store.state.plan.mandate["revoked"])
        self.assertTrue(any(e["kind"] == "TP_UNAVAILABLE" and e["qty"] == D(".012")
                            for e in records), records)
        push(store, "Book", book(2, "50101", "50102")[2])
        push(store, delta=105)
        self.assertEqual(store.state.account.qty, D(".032"))
        remaining, = store.state.live()
        self.assertEqual((remaining.limit_px, remaining.remaining), (D(50300), D(".02")))
        self.assertEqual(store.state.plan.stop, D(48300))
        self.assertTrue(store.verify())

    def test_custom_adverse_target_never_reserves_before_its_own_fill(self):
        p = pullback()
        p["adds"][0]["targets"] = [target(49700, execution="ALO")]
        store = self.start(p)
        self.assertEqual([o.limit_px for o in store.state.live() if o.reduce_only], [D(50300)])
        push(store, "Book", book(1, "49199", "49200", sell_qty="0.003")[2])
        push(store, delta=100)
        self.assertEqual(store.state.account.qty, D(".043"))
        levels = {o.limit_px: o.remaining for o in store.state.live() if o.reduce_only}
        self.assertEqual(levels, {D(50300): D(".04"), D(49700): D(".003")})
        push(store, "Book", book(2, "49700", "49701")[2])
        records = push(store, delta=100)
        self.assertTrue(any(e["kind"] == "TP_UNAVAILABLE" and e["reason"] == "POST_ONLY_WOULD_TAKE"
                            and e["qty"] == D(".003") for e in records), records)
        self.assertTrue(store.state.plan.mandate["revoked"])
        push(store, delta=250)
        self.assertEqual([o.limit_px for o in store.state.live()], [D(50300)])
        self.assertEqual(store.state.plan.stop, D(48300))
        self.assertTrue(store.verify())
