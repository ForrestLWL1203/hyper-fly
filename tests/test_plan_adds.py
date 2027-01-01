"""Proposal increments use the actual paper position and the original authority."""
from decimal import Decimal as D
from unittest import TestCase

from fly.model import Event
from fly.store import Store
from tests.market.test_paper import book, mark
from tests.test_mandate import admitted, push
from tests.test_planning import pullback


def trend(*, second=False, ttl=60000):
    legs = [dict(kind="TREND", execution="IOC", qty="0.006", at_px="50000", limit_px="50100",
                 stop_mark_px="49800", ttl_ms=ttl, targets="SHARED")]
    if second:
        legs.append(legs[0] | dict(at_px="50150", limit_px="50200", stop_mark_px="50000"))
    return pullback(adds=legs)


def short_plan(rolling=False):
    legs = [dict(kind="TREND", execution="IOC", qty="0.006", at_px="49000", limit_px="48900",
                 stop_mark_px="49200", ttl_ms=60000, targets="SHARED")] if rolling else [
        dict(kind="ADVERSE", execution="GTC", qty="0.006", limit_px=level, rest_ttl_ms=600000,
             targets="SHARED") for level in ("49700", "49900", "50100")
    ]
    return pullback(direction="SHORT", anchor="1h.high", invalidation=dict(ref="1h.high", confirm="MARK"),
                    limit_px="49498", stop_mark_px="50300", adds=legs,
                    targets=[dict(execution="GTC", limit_px="48500", share_bps=10000)])


def increments(store):
    return [o for o in store.state.live() if o.action == "ADD"]


class PlanAddTests(TestCase):
    def opened(self, plan, **kwargs):
        store, command = admitted(self, plan=plan, **kwargs)
        push(store, "Command", command)
        self.assertFalse(increments(store))
        push(store, delta=100)
        self.assertNotEqual(store.state.account.qty, 0)
        return store

    def reach(self, store, px="50000", depth="1"):
        push(store, "Book", book(store.state.now, str(int(px) - 1), px, sell_qty=depth)[2])
        push(store, "Mark", mark(0, px)[2])

    def test_whole_group_submitted_once_with_same_identity_after_full_entry(self):
        store = self.opened(pullback(), compact=True)
        batch = increments(store)
        self.assertEqual([o.limit_px for o in batch], [D(49200), D(48900), D(48600)])
        m = store.state.plan.mandate
        self.assertEqual(m["add_ids"], [o.intent_id for o in batch])
        self.assertEqual(len(set(m["add_ids"])), 3)
        for order in batch:
            self.assertEqual(order.decision_id, m["proposal"]["id"])
            self.assertEqual(order.leverage, 5)
            self.assertEqual(order.add_kind, "ADVERSE")
            self.assertEqual(order.qty, D("0.006"))
        push(store, delta=101)
        self.assertEqual([o.status for o in increments(store)], ["RESTING"] * 3)
        self.assertTrue(store.verify())

    def test_partial_entry_uses_real_allowance_and_cannot_trim_the_group(self):
        store = self.opened(pullback(), depth="0.03599")
        self.assertFalse(increments(store))
        self.assertEqual(store.state.plan.mandate["add_ids"], [])
        self.assertEqual(store.state.plan.mandate["revoked"], "ADVERSE_PACE")
        push(store, delta=100)
        self.assertFalse(increments(store))

    def test_fragmentation_consumes_room_reserved_for_add_exits(self):
        # 60 first targets + 3 adds + 3*60 targets would fit. Two partial
        # first fills have already committed 120 working targets instead.
        targets = [dict(execution="GTC", limit_px=str(50300 + i),
                        share_bps=170 if i < 58 else 70) for i in range(60)]
        plan = pullback(execution="GTC", rest_ttl_ms=600000, targets=targets)
        store = self.opened(plan, depth="0.02")
        push(store, "Trade", dict(coin="BTC", block_time=store.state.now + 1, tid="finish",
                                  aggressor="SELL", qty="0.02", px="49499"))
        self.assertEqual(len([o for o in store.state.live() if o.reduce_only]), 120)
        self.assertFalse(increments(store))
        self.assertEqual(store.state.plan.mandate["revoked"], "ORDER_CAPACITY")

    def test_post_only_preflight_cannot_leave_earlier_group_orders(self):
        plan = pullback()
        plan["adds"][-1]["execution"] = "ALO"
        store = self.opened(plan, depth="0.04")  # primary consumes the only ask
        self.assertFalse(increments(store))
        self.assertEqual(store.state.plan.mandate["revoked"], "BOOK_UNAVAILABLE")

    def test_resting_deadlines_are_independent_and_not_extended(self):
        plan = pullback()
        plan["adds"][0]["rest_ttl_ms"] = 200
        store = self.opened(plan)
        push(store, delta=501)
        self.assertEqual([o.limit_px for o in increments(store)], [D("48900"), D("48600")])
        self.assertEqual(len(store.state.plan.mandate["add_ids"]), 3)
        self.assertTrue(store.verify())

    def test_user_cancellation_retires_all_remaining_add_authority(self):
        store = self.opened(pullback())
        push(store, delta=100)
        state = store.state
        push(store, "Control", dict(action="MANUAL_CANCEL", plan_id=state.plan.plan_id,
                                   account_version=state.version, order_id=increments(store)[0].order_id))
        push(store, delta=state.config.cancel_latency_ms)
        self.assertFalse(increments(store))
        self.assertTrue(store.state.plan.mandate["revoked"])
        self.assertEqual([o.remaining for o in store.state.live() if o.reduce_only], [D("0.04")])

    def test_residual_entry_must_finish_even_if_pace_would_already_permit_adds(self):
        plan = pullback(execution="GTC", rest_ttl_ms=600000, adds=pullback()["adds"][:1])
        store = self.opened(plan, depth="0.02")
        self.assertEqual(store.state.account.qty, D("0.02"))
        self.assertFalse(increments(store))
        push(store, "Trade", dict(coin="BTC", block_time=store.state.now + 1, tid="finish",
                                  aggressor="SELL", qty="0.02", px="49499"))
        self.assertEqual(store.state.account.qty, D("0.04"))
        self.assertEqual([o.qty for o in increments(store)], [D("0.006")])

    def test_reconciliation_before_entry_cancel_ack_cannot_restore_add_permission(self):
        plan = pullback(execution="GTC", rest_ttl_ms=600000, adds=pullback()["adds"][:1])
        store = self.opened(plan, depth="0.02")
        primary = next(o for o in store.state.live() if o.opening)
        for qty in ("0.01", "0.02"):
            push(store, "Receipt", dict(order_id=primary.order_id, cumulative_qty=qty))
        push(store, delta=100)
        self.assertEqual(store.state.account.qty, D("0.02"))
        self.assertFalse(increments(store))
        self.assertTrue(store.state.plan.mandate["revoked"])

    def test_short_side_reverses_both_approval_paths(self):
        store = self.opened(short_plan())
        self.assertEqual([o.side for o in increments(store)], [-1] * 3)
        store = self.opened(short_plan(rolling=True))
        self.reach(store, "49000")
        self.assertEqual(store.state.plan.stop, D("49200"))
        self.assertFalse(increments(store))
        push(store)
        push(store, delta=100)
        self.assertEqual(store.state.account.qty, D("-0.046"))
        self.assertGreater(store.state.plan.profit_floor, 0)

    def test_trend_requires_persisted_tighter_stop_before_new_order(self):
        store = self.opened(trend(), compact=True)
        self.reach(store)
        self.assertEqual(store.state.plan.stop, D("49800"))
        self.assertFalse(increments(store))
        store.close()
        store = self.enterContext(Store(self.db_path, compact=True))
        push(store)
        self.assertEqual([o.add_kind for o in increments(store)], ["ROLL"])
        self.assertGreater(store.state.plan.profit_floor, 0)
        push(store, delta=100)
        self.assertEqual(store.state.account.qty, D("0.046"))
        self.assertEqual(len(store.state.plan.mandate["add_ids"]), 1)
        self.assertTrue(store.verify())

    def test_same_batch_does_not_confirm_protection_and_each_tranche_waits_for_its_own_ack(self):
        store = self.opened(trend(second=True))
        for i, (px, stop, qty) in enumerate((("50000", "49800", "0.046"), ("50150", "50000", "0.052"))):
            seq, at = store.state.seq, store.state.now + 1
            store.apply_group([Event(f"mark{i}", seq + 1, at, "Mark", mark(0, px)[2]),
                               Event(f"book{i}", seq + 2, at, "Book", book(at, str(int(px) - 1), px)[2])])
            self.assertFalse(increments(store))
            self.assertEqual(store.state.plan.stop, D(stop))
            push(store)
            self.assertEqual(len(increments(store)), 1)
            push(store, delta=100)
            self.assertEqual(store.state.account.qty, D(qty))
        self.assertNotIn("MANDATE_ADD/" + store.state.plan.plan_id, store.state.timers)
        self.assertTrue(store.verify())

    def test_reversal_between_tightening_and_confirmation_does_not_add(self):
        store = self.opened(trend())
        self.reach(store)
        push(store, "Mark", mark(0, "49990")[2])
        self.assertFalse(increments(store))
        self.assertEqual(store.state.plan.stop, D("49800"))
        self.assertTrue(store.state.plan.mandate["revoked"])

    def test_small_actual_fill_fails_combined_stress_profit_after_tightening(self):
        store = self.opened(trend(), depth="0.003")
        self.reach(store)
        push(store)
        self.assertFalse(increments(store))
        self.assertEqual(store.state.plan.mandate["revoked"], "PROFIT_FLOOR")
        self.assertEqual(store.state.plan.stop, D("49800"))
        self.assertIsNone(store.state.plan.profit_floor)

    def test_gap_or_disputed_receipt_between_tightening_and_ack_withdraws_authority(self):
        for kind in ("Gap", "Receipt"):
            with self.subTest(kind=kind):
                store = self.opened(trend())
                self.reach(store)
                entry = next(o for o in store.state.orders.values() if o.opening)
                data = (dict(stream="Book", active=True) if kind == "Gap"
                        else dict(order_id=entry.order_id, cumulative_qty="0.02"))
                push(store, kind, data)
                if kind == "Receipt":
                    push(store, kind, data | dict(cumulative_qty="0.04"))
                self.reach(store)
                push(store)
                self.assertFalse(increments(store))
                self.assertTrue(store.state.plan.mandate["revoked"])
                self.assertEqual(store.state.plan.stop, D("49800"))
                self.assertTrue(store.verify())

    def test_partial_trend_fill_cannot_unlock_next_tranche(self):
        store = self.opened(trend(second=True))
        self.reach(store, depth="0.003")
        push(store)
        push(store, delta=100)
        self.assertEqual(store.state.account.qty, D("0.043"))
        self.assertTrue(store.state.plan.mandate["revoked"])
        self.reach(store, "50150")
        push(store)
        self.assertFalse(increments(store))
        self.assertEqual(store.state.plan.stop, D("49800"))

    def test_expired_trend_authority_cannot_be_reactivated(self):
        store = self.opened(trend(ttl=400))
        push(store, delta=400)
        self.assertTrue(store.state.plan.mandate["revoked"])
        self.reach(store)
        push(store)
        self.assertFalse(increments(store))
        self.assertEqual(store.state.plan.stop, D("48300"))

    def test_order_cannot_arrive_on_expiry_boundary(self):
        store = self.opened(trend(ttl=103))
        self.reach(store)
        push(store)
        self.assertEqual(store.state.plan.stop, D("49800"))
        self.assertEqual(store.state.plan.mandate["revoked"], "ADD_EXPIRED")
        self.assertFalse(increments(store))
