"""Intent ownership under fills, cancellations, retries and delayed receipts."""

import unittest
from decimal import Decimal as D

from fly.decision.ledger import addition_history, project
from fly.store import _pack, _unpack
from fly.strategies import payload
from tests.support import rows
from tests.test_ai_exit import request
from tests.test_cancel_race import play
from tests.test_controls import send


def inputs(style="conservative", **overrides):
    items = rows()[:4]
    items[0]["payload"] = payload(style) | dict(order_latency_ms=0)
    items[3]["payload"].update(
        qty="0.005",
        plan=dict(allow_adverse_add=True, max_added_qty="0.020", risk_usd="23", stop_mark_px="84000"),
    )
    items[3]["payload"].update(overrides)
    return items


def opened(style="conservative"):
    state = play(inputs(style))
    state, _ = send(state, "Mark", dict(mark="84500"))
    return send(state, "Book", dict(book_id="down", bids=[["84497", "1"]], asks=[["84501", "1"]]))[0]


def resting(s, px=84500, *, fallback=False, qty="0.003"):
    options = {}
    if fallback:
        options["on_expiry"] = dict(action="IOC_REMAINDER", limit_px="84502", until_ms=s.now + 2000)
    return request(s, "ADD", qty=qty, execution="ALO", limit_px=str(px), rest_ttl_ms=200, **options)


def sell(s, qty, px=84500):
    return send(
        s,
        "Trade",
        dict(
            coin="BTC",
            tid=f"t-{s.seq}",
            block_time=s.now + 1,
            aggressor="SELL",
            px=str(px),
            qty=qty,
        ),
    )[0]


def clock(s, delta):
    return send(s, "Clock", {}, delta=delta)[0]


def lines(s):
    return "\n".join(project(s, [])["lines"])


class ManagedIntentTests(unittest.TestCase):
    def test_parallel_orders_occupy_slots_until_confirmation_not_cancel_request(self):
        s, _ = resting(opened())
        first = s.live()[0]
        s, _ = resting(s, 84499)
        self.assertIn("已用0 预占2 可用0", lines(s))
        self.assertNotIn("ADD", project(s, [])["actions"])
        s, records = resting(s, 84498)
        self.assertEqual(records[0]["reason"], "ADVERSE_LIMIT")
        s, _ = request(s, "CANCEL", order_id=first.order_id)
        self.assertEqual(s.orders[first.order_id].status, "CANCEL_PENDING")
        self.assertIn("已用0 预占2 可用0", lines(s))
        s, records = resting(s, 84498)
        self.assertEqual(records[0]["reason"], "ADVERSE_LIMIT")
        s = clock(s, 30)
        self.assertIn("已用0 预占1 可用1", lines(s))
        s, records = resting(s, 84498)
        self.assertEqual(records[0]["kind"], "APPROVED")
        self.assertEqual(len(s.live()), 2)

    def test_partial_cancel_and_replacement_count_one_intent_even_after_restart(self):
        s, _ = resting(opened(), qty="0.004")
        first = s.live()[0]
        s = sell(sell(s, "0.001"), "0.001")
        self.assertEqual(s.plan.adverse_intents, {first.intent_id})
        self.assertIn("已用1 预占0 可用1", lines(s))
        s, _ = request(s, "CANCEL", order_id=first.order_id)
        s = sell(s, "0.001")
        restored = _unpack(_pack(s))
        s = clock(restored, 30)
        self.assertEqual(s.orders[first.order_id].canceled, D("0.001"))
        s, records = request(
            s, "ADD", qty="0.001", execution="IOC", limit_px="84501", replaces_order_id=first.order_id
        )
        self.assertEqual(records[0]["kind"], "APPROVED")
        self.assertEqual(s.account.qty, D("0.009"))
        self.assertEqual(s.plan.added, D("0.004"))
        self.assertEqual(s.plan.adverse_intents, {first.intent_id})
        self.assertEqual(len(addition_history(s)), 1)
        self.assertEqual(addition_history(s)[0]["filled"], D("0.004"))
        s, records = request(
            s, "ADD", qty="0.001", execution="IOC", limit_px="84501", replaces_order_id=first.order_id
        )
        self.assertEqual(records[0]["reason"], "ALREADY_REPLACED")
        self.assertEqual(s.account.qty, D("0.009"))

    def test_expiry_uses_only_post_cancel_remainder_once(self):
        s, _ = resting(opened(), fallback=True, qty="0.004")
        first = s.live()[0]
        s = clock(sell(s, "0.001"), 199)
        self.assertEqual(s.orders[first.order_id].status, "CANCEL_PENDING")
        s = sell(s, "0.001")
        s = clock(_unpack(_pack(s)), 29)
        child = s.orders[first.order_id + "~ioc"]
        self.assertEqual(
            (child.filled, child.intent_id, child.add_kind), (D("0.002"), first.intent_id, "ADVERSE")
        )
        self.assertEqual(s.account.qty, D("0.009"))
        self.assertEqual(s.plan.adverse_intents, {first.intent_id})
        self.assertEqual(addition_history(s)[0]["filled"], D("0.004"))
        self.assertEqual([r["role"] for r in s.fills], ["taker", "maker", "maker", "taker"])
        self.assertEqual(clock(s, 500).fills, s.fills)

    def test_guard_revokes_expiry_during_cancel_and_reports_the_actual_exit(self):
        s, _ = resting(opened(), fallback=True, qty="0.004")
        first = s.live()[0]
        s = clock(sell(s, "0.001"), 199)
        s, _ = send(s, "Book", dict(book_id="late", bids=[["83977", "1"]], asks=[["83998", "1"]]))
        s, _ = send(s, "Mark", dict(mark="83990"))
        self.assertIsNone(s.orders[first.order_id].fallback_px)
        self.assertEqual(s.account.qty, 0)
        s = clock(_unpack(_pack(s)), 29)
        self.assertNotIn(first.order_id + "~ioc", s.orders)
        self.assertIsNone(s.plan)
        self.assertEqual(s.rounds[-1]["adverse_adds"], 1)
        self.assertIn("已平累计-6.0686629", lines(s))
        self.assertIn("上轮多仓止损 触发价84000 成交均价83977 全程手续费0.4306629", lines(s))

    def test_disputed_receipt_keeps_expired_authorization_reserved_until_reconciled(self):
        s, _ = resting(opened(), fallback=True)
        first = s.live()[0]
        s = clock(s, 200)
        s, _ = send(s, "Receipt", dict(order_id=first.order_id, cumulative_qty="0.001"))
        s = clock(s, 29)
        self.assertFalse(s.live())
        self.assertEqual(s.account.qty, D("0.005"))
        self.assertIn("已用0 预占1 可用1", lines(s))
        self.assertIn("待增占253.506", lines(s))
        self.assertEqual(project(s, [])["actions"], ["WAIT", "CANCEL"])
        resolved, _ = send(s, "Receipt", dict(order_id=first.order_id, cumulative_qty="0"))
        self.assertEqual(resolved.plan.adverse_intents, {first.intent_id})
        self.assertEqual(resolved.account.qty, D("0.008"))
        revoked, _ = request(s, "CANCEL", order_id=first.order_id)
        revoked, _ = send(revoked, "Receipt", dict(order_id=first.order_id, cumulative_qty="0"))
        self.assertFalse(revoked.plan.adverse_intents)
        self.assertEqual(revoked.account.qty, D("0.005"))
        self.assertIn("已用0 预占0 可用2", lines(revoked))

    def test_one_command_cannot_hide_many_adverse_intents(self):
        s = opened()
        legs = [
            dict(
                intent_id=f"leg{i}",
                execution="ALO",
                qty="0.002",
                limit_px=str(84500 - i),
                rest_ttl_ms=200,
            )
            for i in range(3)
        ]
        s, records = request(s, "ADD", plan_id="open", batch_id="three", legs=legs)
        self.assertEqual(records[0]["reason"], "ADVERSE_LIMIT")
        self.assertFalse(s.live())
        s, records = request(s, "ADD", plan_id="open", batch_id="two", legs=legs[:2])
        self.assertEqual(records[0]["kind"], "APPROVED")
        self.assertIn("已用0 预占2 可用0", lines(s))
        s = sell(s, "0.004", 84499)
        self.assertEqual(s.plan.adverse_intents, {"leg0", "leg1"})
        self.assertEqual(s.plan.added, D("0.004"))
        self.assertEqual([row["intent_id"] for row in addition_history(s)], ["leg0", "leg1"])
        self.assertIn("独立加仓已批2次(提交时逆势2)", lines(s))
        s, records = resting(s)
        self.assertEqual(records[0]["reason"], "ADVERSE_LIMIT")

    def test_five_aggressive_intents_are_distinct_even_if_prices_are_identical(self):
        s = opened("aggressive")
        for i in range(5):
            s, records = request(s, "ADD", execution="IOC", limit_px="84501", qty="0.001")
            self.assertEqual(records[0]["kind"], "APPROVED")
            self.assertEqual(len(s.plan.adverse_intents), i + 1)
        self.assertIn("已用5 预占0 可用0", lines(s))
        s, records = request(s, "ADD", execution="IOC", limit_px="84501", qty="0.001")
        self.assertEqual(records[0]["reason"], "ADVERSE_LIMIT")
        self.assertEqual(s.account.qty, D("0.010"))

    def test_primary_open_remainder_is_not_an_independent_add(self):
        items = inputs(
            execution="ALO",
            limit_px="84500",
            rest_ttl_ms=200,
            on_expiry=dict(
                action="IOC_REMAINDER", limit_px="84502", until_ms=rows()[3]["recv_ms"] + 2000
            ),
        )
        items[2]["payload"].update(bids=[["84497", "1"]], asks=[["84501", "1"]])
        s = play(items)
        s = sell(s, "0.002")
        s, _ = send(s, "Mark", dict(mark="84499"))
        s = clock(clock(s, 198), 30)
        self.assertEqual(s.account.qty, D("0.005"))
        self.assertEqual(s.plan.opening_notional, D("422.503"))
        self.assertFalse(s.plan.adverse_intents)
        self.assertEqual(s.plan.added, 0)
        self.assertFalse(addition_history(s))
        self.assertIn("已用0 预占0 可用2", lines(s))

    def test_chasing_partial_open_rechecks_first_cap_without_new_adverse_slot(self):
        items = inputs(execution="ALO", limit_px="84500", rest_ttl_ms=200, qty="0.01183")
        items[2]["payload"].update(bids=[["84497", "1"]], asks=[["84501", "1"]])
        s = sell(play(items), "0.001")
        s, _ = request(s, "CANCEL", order_id="open")
        s = clock(s, 30)
        s, records = request(
            s, "ADD", qty="0.01083", execution="IOC", limit_px="84700", replaces_order_id="open"
        )
        self.assertEqual(records[0]["reason"], "FIRST_LIMIT")
        self.assertEqual(s.plan.opening_notional, D("84.5"))
        s, records = request(
            s, "ADD", qty="0.01083", execution="IOC", limit_px="84502", replaces_order_id="open"
        )
        self.assertEqual(records[0]["kind"], "APPROVED")
        self.assertEqual(s.plan.opening_notional, D("999.64583"))
        self.assertFalse(s.plan.adverse_intents)
        self.assertEqual(s.plan.added, 0)

    def test_multiple_opening_legs_share_cap_and_reserve_adverse_slots(self):
        items = inputs()[:3]
        items[2]["payload"].update(bids=[["84497", "1"]], asks=[["84501", "1"]])
        s = play(items)
        legs = [
            dict(
                intent_id=f"entry{i}",
                execution="ALO",
                qty="0.002",
                limit_px=str(84500 - i),
                rest_ttl_ms=200,
            )
            for i in range(3)
        ]
        s, records = request(
            s,
            "OPEN",
            direction="LONG",
            plan=inputs()[3]["payload"]["plan"],
            plan_id="multi",
            batch_id="entries",
            legs=legs,
        )
        self.assertEqual(records[0]["kind"], "APPROVED")
        self.assertIn("已用0 预占2 可用0", lines(s))
        s = sell(s, "0.002")
        self.assertIn("已用0 预占2 可用0", lines(s))
        s = sell(s, "0.004", 84498)
        self.assertEqual(s.plan.adverse_intents, {"entry1", "entry2"})
        self.assertEqual(s.plan.opening_notional, D("506.994"))
        self.assertEqual(s.plan.added, D("0.004"))

    def test_rejected_open_returns_original_plan_size_hint_without_auto_ordering(self):
        initial = inputs()[:3]
        s = play(initial)
        s, records = request(
            s,
            "OPEN",
            direction="LONG",
            plan=inputs()[3]["payload"]["plan"],
            qty="0.020",
            limit_px="85000",
            execution="IOC",
        )
        rejection = records[0]
        self.assertEqual(rejection["reason"], "FIRST_LIMIT")
        self.assertEqual(rejection["risk"]["max_qty"], D("0.01176"))
        self.assertFalse(s.orders)
        self.assertFalse(s.plan)
        self.assertIn("按原方案当时最多0.01176 BTC", project(s, records)["changes"][0])
