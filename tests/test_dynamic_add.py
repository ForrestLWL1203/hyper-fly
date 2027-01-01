"""Dynamic add capacity, historical mandates and round-net stop references."""

from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D
from unittest import TestCase

from fly.decision.add_preview import preview
from fly.decision.ledger import order_refs, project
from fly.decision.protocol import permissions
from fly.execution_plan import restore_room
from fly.store import _pack, _unpack
from fly.valuation import exit_estimate, protection_estimate, stress_net
from tests.test_ai_exit import request
from tests.test_controls import send
from tests.test_managed_protection import flat, market


def open_round(short=False, *, version=10, **plan):
    state, _ = request(
        flat(short), "OPEN", direction="SHORT" if short else "LONG",
        position_policy=version, complete_entry=True, leverage=5, execution="IOC",
        qty="0.05", limit_px="100000", plan=dict(stop_mark_px="101000" if short else "99000", **plan),
    )
    return market(state, 100500 if short else 99500, short=short)


def increase(state, qty, **changes):
    return request(state, "ADD", position_policy=10, execution="IOC", qty=qty,
                   limit_px=str(state.mark), **changes)


class DynamicAddTests(TestCase):
    def test_new_round_accepts_discretionary_adds_and_retains_pace_after_restart(self):
        for short in (False, True):
            s = _unpack(_pack(open_round(short)))
            before = deepcopy(s)
            self.assertTrue(s.plan.dynamic_add)
            self.assertIn("逆势可加≤0.025BTC", preview(s))
            self.assertIn("ADD", project(s, [])["actions"])
            self.assertEqual(before, s)
            self.assertEqual(increase(s, "0.02501")[1][0]["reason"], "ADVERSE_PACE")
            s, log = increase(s, "0.025")
            self.assertEqual(log[0]["kind"], "APPROVED")
            self.assertEqual(abs(s.account.qty), D(".075"))
            self.assertEqual(s.plan.added, D(".025"))
            self.assertEqual(len(s.plan.adverse_intents), 1)
            s = _unpack(_pack(s))
            self.assertNotIn("ADD", project(s, [])["actions"])
            self.assertEqual(increase(s, "0.001")[1][0]["reason"], "ADVERSE_PACE")

    def test_quote_only_uses_visible_remaining_depth_and_counts_live_orders(self):
        s = open_round()
        s, _ = request(s, "ADD", position_policy=10, execution="GTC", qty="0.007",
                       limit_px="99400", rest_ttl_ms=5000)
        self.assertIn("可加≤0.018BTC", preview(s))
        s.book.asks = [(D(99500), D(0)), (D(99501), D("0.001999"))]
        self.assertIn("首档99501逆势可加≤0.00199BTC", preview(s))
        s.book.asks[1] = (D(99501), D(".0001"))
        self.assertIn("低于最小名义额", preview(s))
        s.gaps.add("Book")
        self.assertFalse(preview(s))

    def test_risk_notional_margin_and_slots_are_independent(self):
        s = open_round()
        s.plan.target = D(60)
        self.assertIn("可加≤0.00083BTC", preview(s))
        self.assertEqual(increase(s, "0.00083")[1][0]["kind"], "APPROVED")
        self.assertEqual(increase(s, "0.00084")[1][0]["reason"], "RISK_BUDGET")
        s.plan.target = D(100)
        s.plan.adverse_intents = {str(i) for i in range(s.config.adverse_limit)}
        self.assertIn("逆势次数超限", preview(s))
        self.assertEqual(increase(s, "0.001")[1][0]["reason"], "ADVERSE_LIMIT")
        s.plan.adverse_intents.clear()
        s.plan.leverage = 1
        self.assertIn("保证金不足", preview(s))
        s.plan.leverage = 5
        s.config = replace(s.config, exposure_target=D("1"))
        self.assertIn("敞口超限", preview(s))

    def test_roll_must_preserve_pressure_profit_and_proposal_does_not_latch_it(self):
        s = market(open_round(), 104000)
        s, _ = request(s, "PROTECT", stop_mark_px="102000")
        old = stress_net(s, s.plan.stop)
        self.assertIn("顺势可加0BTC(滚仓削弱利润保护)", preview(s))
        self.assertIsNone(s.plan.profit_floor)
        self.assertEqual(increase(s, "0.001")[1][0]["reason"], "PROFIT_DILUTION")
        s, log = increase(s, "0.01", stop_mark_px="103200")
        self.assertEqual(log[0]["kind"], "APPROVED")
        self.assertGreater(s.plan.profit_floor, old)
        self.assertEqual(s.plan.profit_floor, stress_net(s, s.plan.stop))

    def test_reduction_does_not_require_restoration_or_reset_charges(self):
        s = open_round()
        s, _ = request(s, "REDUCE", position_policy=10, execution="IOC", qty="0.01", limit_px="99499")
        self.assertEqual(s.account.qty, D(".04"))
        self.assertEqual(restore_room(s), 0)
        self.assertIn("可加≤0.02BTC", preview(s))
        losses, paid = s.plan.losses, s.plan.paid
        s, log = increase(s, "0.01")
        self.assertEqual(log[0]["kind"], "APPROVED")
        self.assertEqual(s.plan.losses, losses)
        self.assertGreater(s.plan.paid, paid)
        self.assertEqual(s.plan.restored, 0)
        self.assertEqual(s.account.qty, D(".05"))

    def test_legacy_zero_is_binding_after_reload_even_with_newer_command(self):
        s = _unpack(_pack(open_round(version=9, allow_adverse_add=True, max_added_qty="0")))
        self.assertFalse(s.plan.dynamic_add)
        view = project(s, [])
        self.assertNotIn("ADD", view["actions"])
        p = permissions(s, order_refs(s), [], view["actions"], executable=True, timeout_ms=30000)
        self.assertEqual(p["position_policy"], 9)
        self.assertEqual(increase(s, "0.001")[1][0]["reason"], "ADD_LIMIT")
        s = open_round(version=9, allow_adverse_add=False, max_added_qty="0.05")
        self.assertEqual(increase(s, "0.001")[1][0]["reason"], "ADD_NOT_ALLOWED")

    def test_retired_fields_rejected_at_durable_boundary(self):
        for field in (dict(allow_adverse_add=False), dict(max_added_qty="0"), dict(risk_usd="10")):
            with self.assertRaisesRegex(ValueError, f"UNKNOWN_FIELD:{next(iter(field))}"):
                open_round(**field)
        s = open_round()
        with self.assertRaisesRegex(ValueError, "RESTORE_LIMIT"):
            request(s, "MANAGE", position_policy=10, plan_id=s.plan.plan_id, restore_qty="0.002",
                    add=[dict(qty="0.002", limit_px="99500", execution="IOC")])


class ProtectionEstimateTests(TestCase):
    def test_passing_average_entry_is_not_break_even_for_either_side(self):
        for short in (False, True):
            side = -1 if short else 1
            s = market(open_round(short), 100000 + side * 500, short=short)
            s, _ = request(s, "PROTECT", stop_mark_px=str(100000 + side * 50))
            s, _ = send(s, "FundingSettled", dict(settlement_ms=s.now, oracle_px="100000",
                                                  rate="-0.0001" if short else "0.0001"))
            v = protection_estimate(s)
            self.assertEqual(v["break_even"], 99900 if short else 100101)
            self.assertEqual(v["stress_break_even"], 99800 if short else 100201)
            self.assertEqual(v["stop_net"], D("-2.498875") if short else D("-2.501125"))
            self.assertLess(v["stress_net"], v["stop_net"])
            text = " ".join(project(s, [])["lines"])
            self.assertIn("压力下未保本", text)
            self.assertIn("压力保本止损价" + str(v["stress_break_even"]), text)
            stop = v["stress_break_even"]
            self.assertGreaterEqual(stress_net(s, stop), 0)
            self.assertLess(stress_net(s, stop - side), 0)

    def test_realized_proceeds_and_funding_reserve_after_trim(self):
        s = market(open_round(), 102000)
        s, _ = request(s, "REDUCE", position_policy=10, execution="IOC", qty="0.02", limit_px="101999")
        s.config = replace(s.config, funding_reserve=D(4))
        booked = exit_estimate(s)["booked"]
        self.assertGreater(booked, 0)
        view = protection_estimate(s)
        self.assertLess(view["break_even"], s.account.entry_px)
        self.assertEqual(view["stop_net"], booked + s.account.unrealized(s.plan.stop)
                         - abs(s.account.qty) * s.plan.stop * s.config.taker_rate)
        price = view["stress_break_even"]
        self.assertGreaterEqual(stress_net(s, price), 0)
        self.assertLess(stress_net(s, price - 1), 0)

    def test_add_pending_can_consume_the_profit_previously_protected(self):
        s = market(open_round(), 102000)
        s, _ = request(s, "REDUCE", position_policy=10, execution="IOC", qty="0.02", limit_px="101999")
        self.assertIn("压力下已锁利", " ".join(project(s, [])["lines"]))
        original = protection_estimate(s)
        s, _ = request(s, "ADD", position_policy=10, execution="GTC", qty="0.01",
                       limit_px="99990", rest_ttl_ms=5000)
        self.assertEqual(protection_estimate(s), original)
        self.assertIn("含待增风险 压力下未保本", " ".join(project(s, [])["lines"]))
