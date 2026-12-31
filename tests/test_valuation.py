"""Protected BTC sessions report net estimates, not an extra loss trigger."""

import unittest
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D, localcontext

from fly.decision.ledger import first_size_hint, project
from fly.ledger import Account, apply_fill
from fly.market.paper import _observe, _Round
from fly.matching import make_book
from fly.model import Config
from fly.orders import Order, Plan
from fly.state import State
from fly.strategies import payload
from fly.valuation import exit_estimate, stress_net
from tests.test_ai_exit import open_position


def account(style="aggressive"):
    cfg, version = Config.initial(payload(style))
    return State(
        cfg,
        Account(cfg.initial_cash),
        1000,
        execution_version=version,
        mark=D(104000),
        mark_ms=1000,
        book_ms=1000,
        book=make_book("b", [["104000", "1"]], [["104001", "1"]]),
    )


def position(side=1):
    state = account()
    plan = Plan.open(
        dict(
            command_id="p",
            direction="LONG" if side > 0 else "SHORT",
            plan=dict(
                stop_mark_px="99000" if side > 0 else "101000",
                risk_usd="80",
                allow_adverse_add=True,
                max_added_qty="0.1",
            ),
        ),
        state.config,
        D("5000"),
    )
    state.plan = plan
    plan.started_ms = 10
    plan.first_fill_px = D(100000)
    plan.opening_notional = D(5000)
    plan.entry_fees_left = plan.paid = D("2.25")
    apply_fill(state.account, D(".05") * side, D(100000), D("2.25"))
    state.fills.append(
        dict(
            kind="FILL",
            plan_id="p",
            time_ms=10,
            side=side,
            qty=D(".05"),
            px=D(100000),
            fee=D("2.25"),
            realized=D(0),
            role="taker",
        )
    )
    return state


def pending():
    return Order(
        "add",
        "intent",
        "add",
        "d",
        "p",
        "ADD",
        1,
        D(".05"),
        D(104000),
        "IOC",
        2000,
        1000,
        reference_px=D(104000),
        entry_px=D(100000),
    )


def text(state, excursions=()):
    return "\n".join(project(state, [], excursions)["lines"])


class ValuationTests(unittest.TestCase):
    def test_documented_roll_requires_tighter_stop_and_pays_both_sides(self):
        s = position()
        add = pending()
        before = deepcopy(s)
        with localcontext() as ctx:
            ctx.prec = 4
            self.assertEqual(stress_net(s, D(102000)), D("90.357295"))
            self.assertEqual(stress_net(s, D(102000), [add]), D("-19.37541"))
            self.assertEqual(stress_net(s, D(103200), [add]), D("100.450644"))
        self.assertEqual(s, before)

    def test_fallback_is_mutually_exclusive_and_only_remaining_qty_is_reserved(self):
        s = position()
        s.config = replace(s.config, funding_reserve=D("1.25"))
        order = replace(
            pending(),
            filled=D(".02"),
            execution="ALO",
            limit_px=D(103500),
            fallback_px=D(104000),
            fallback_until=2500,
        )
        same = replace(pending(), qty=D(".03"))
        stop = D(102000)
        self.assertEqual(stress_net(s, stop), D("90.357295") - D("1.25"))
        self.assertEqual(stress_net(s, stop, [order]), stress_net(s, stop, [same]))
        tp = replace(pending(), action="REDUCE", side=-1, limit_px=D(120000))
        favorable = replace(pending(), limit_px=D(100000))
        self.assertEqual(stress_net(s, stop, [tp, favorable]), stress_net(s, stop))
        self.assertGreater(stress_net(s, stop, [favorable], all_filled=True), stress_net(s, stop))
        self.assertLess(stress_net(s, stop, [same, order]), stress_net(s, stop, [order]))

    def test_short_exit_uses_asks_and_stress_buys_higher(self):
        s = position(-1)
        s.book = make_book("asks", [["94999", "1"]], [["95000", "0.02"], ["96000", "0.03"]])
        before = deepcopy(s)
        trial = exit_estimate(s)
        self.assertEqual(trial["avg_px"], D(95600))
        self.assertEqual(trial["fee"], D("2.151"))
        self.assertEqual(trial["remaining_net"], D("215.599"))
        self.assertEqual(trial["round_net"], trial["remaining_net"])
        self.assertEqual(stress_net(s, D(98000)), D("95.1") - D("2.25") - D("4.9049") * D(".45"))
        self.assertEqual(s, before)

    def test_late_funding_reductions_and_cash_do_not_leak_between_rounds(self):
        s = position()
        a, p = s.account, s.plan
        p.start_equity = D(5030)
        a.realized = D(30)
        a.funding = D(-4)
        a.expenses = D(9)
        gross = apply_fill(a, D("-.02"), D(102000), D(".918"))
        p.entry_fees_left = D("1.35")
        s.fills.append(
            dict(
                plan_id="p",
                time_ms=30,
                side=-1,
                qty=D(".02"),
                px=D(102000),
                fee=D(".918"),
                realized=gross,
                role="taker",
            )
        )
        s.funding = [
            dict(plan_id="p", settlement_ms=40, qty=D(".03"), amount=D(3)),
            dict(plan_id="old", settlement_ms=5, qty=D(".01"), amount=D(-2)),
            dict(plan_id="p", settlement_ms=30, qty=D(".05"), amount=D(-5)),
        ]
        s.book = make_book("lower", [["99000", "1"]], [["99001", "1"]])
        view = exit_estimate(s)
        self.assertEqual(view["funding"], D(-2))
        self.assertEqual(view["remaining_funding"], D(0))
        self.assertEqual(view["closed_net"], D(28))
        self.assertEqual(view["remaining_net"], D("-32.6865"))
        self.assertEqual(view["round_net"], D("3.4955"))
        self.assertEqual(
            stress_net(s, D(99000)), D("34.832") + D(".03") * (D(98901) * D(".99955") - D(100000))
        )
        lines = text(s)
        for field in ("已平累计28", "回合起始5030", "另计成本9", "即平后累计31.4955", "自选预算80"):
            self.assertIn(field, lines)
        # A maker reduction at the boundary was included in this settlement.
        s.fills[-1]["role"] = "maker"
        s.funding[-1]["qty"] = D(".03")
        self.assertEqual(exit_estimate(s)["remaining_funding"], D(-2))

    def test_partial_and_stale_depth_do_not_create_exit_or_erase_peak(self):
        s = position()
        rounds = {}
        _observe(rounds, None, s, s.fills)
        original = rounds["p"].peak_exit_usd
        self.assertEqual(original, D("195.41"))
        restored = _Round(**vars(rounds["p"]))
        rounds = {"p": restored}
        s.now += 1
        s.book.bids = [(D(200000), D(".02"))]
        _observe(rounds, None, s, [])
        trial = exit_estimate(s)
        self.assertEqual(trial["filled_qty"], D(".02"))
        self.assertIsNone(trial["round_net"])
        self.assertIsNone(trial["remaining_net"])
        self.assertIn("深度缺0.03", text(s, [restored.report(s)]))
        self.assertEqual(restored.peak_exit_usd, original)
        s.gaps.add("Book")
        self.assertIsNone(exit_estimate(s)["avg_px"])
        self.assertIn("即平净/回吐未知", text(s))
        self.assertIn("PROTECT", project(s, [])["actions"])
        s.gaps.add("Mark")
        self.assertNotIn("PROTECT", project(s, [])["actions"])
        s.gaps.clear()
        s.book.bids = [(D(102000), D(".05"))]
        _observe(rounds, None, s, [])
        self.assertIn("即平峰195.41 回吐99.955", text(s, [restored.report(s)]))
        future = dict(restored.report(s), peak_exit_ms=s.now + 1, peak_exit_usd=D(9000))
        self.assertIn("即平峰/回吐未知", text(s, [future]))
        self.assertNotIn("即平峰9000", text(s, [future]))
        old = _Round(**{k: v for k, v in vars(restored).items() if not k.startswith("peak_exit")})
        self.assertNotIn("peak_exit_ms", old.report(s))
        self.assertIn("标记净峰", text(s, [old.report(s)]))

    def test_open_size_uses_unrounded_cash_and_floors_both_sides_to_lots(self):
        s = account()
        s.account.cash = D("4967.35166575")
        s.book = make_book("b", [["48313", "1"]], [["48314", "1"]])
        before = deepcopy(s)
        with localcontext() as ctx:
            ctx.prec = 4
            self.assertIn("多0.1023BTC@48314 空0.1023BTC@48313", first_size_hint(s))
        self.assertEqual(s, before)
        self.assertLessEqual(D("0.10230") * D("48420"), s.account.cash)
        self.assertGreater(D("0.10281") * D("48420"), s.account.cash)
        s.book.bids = [(D(48313), D(0)), (D(48000), D("0.01"))]
        s.book.asks = [(D(50000), D(1))]
        s.account.cash = D("5024.99999")
        self.assertIn("多0.09999BTC@50000 空0.10416BTC@48000", first_size_hint(s))
        s.account.cash = D(5025)
        self.assertIn("多0.1BTC@50000", first_size_hint(s))
        s.book.bids = []
        s.account.cash = D(9)
        self.assertIn("多预留后不足最小名义额 空缺报价", first_size_hint(s))

    def test_prompt_budget_is_locked_but_exposure_tracks_equity(self):
        s = account("conservative")
        self.assertIn("首仓≤0.2倍权益", text(s))
        self.assertIn("多0.00956BTC@104001", first_size_hint(s))
        self.assertNotIn("理论余", text(s))
        self.assertIn("计划亏损上限25 USD", text(s))
        self.assertNotIn("硬止损距首笔", text(s))
        s = position()
        s.mark = D(140045)
        s.plan.profit_floor = D(8)
        o = replace(
            pending(),
            status="RESTING",
            execution="ALO",
            limit_px=D(99050),
            add_kind="ADVERSE",
            fallback_px=D(100000),
            fallback_until=2000,
            ttl=2000,
        )
        s.orders[o.order_id] = o
        s.plan.adverse_intents.add(o.intent_id)
        result = text(s)
        self.assertIn("总名义≤35000 待增占5000 理论余22997.75", result)
        self.assertIn("已用1 预占0 可用4", result)
        self.assertIn("计划亏损上限100 USD 自选预算80", result)
        self.assertIn("待增全成压力回合净", result)
        self.assertIn("压力利润底线8", result)
        s.plan.adverse_intents.clear()
        self.assertIn("已用0 预占1 可用4", text(s))
        changes = project(
            s,
            [
                dict(kind="PROTECTION_TIGHTENED", prior_stop=99000, stop=100000, protection_version=2),
                dict(kind="REJECTED", action="ADD", reason="PROFIT_DILUTION"),
            ],
        )["changes"]
        self.assertEqual(changes, ["标记止损已收紧99000→100000 保护v2", "加仓被拒(滚仓削弱利润保护)"])

    def test_recent_round_sample_is_bounded_and_does_not_guess_at_unknown_values(self):
        s = account()
        s.now = 50_000_000
        s.rounds = [
            dict(reason="FLAT", closed_ms=s.now - age, uncertain=uncertain, net=D(net))
            for age, uncertain, net in (
                (5000000, False, "100"), (50000, False, "5"),
                (5000, True, "-4"), (100, False, "-2.75"),
            )
        ]
        self.assertIn("12h内最近回合净(旧→新)5/未知/-2.75", text(s))
        s.now += 12 * 3600000
        self.assertNotIn("最近回合净", text(s))

    def test_last_stop_reports_real_average_fee_and_change_without_guessing(self):
        s = account()
        s.rounds = [dict(plan_id="p", reason="STOP", stop=D(100000))]
        s.orders["exit"] = replace(pending(), origin="GUARD", usage="STOP", side=-1)
        s.orders["exit"].status = "FILLED"
        s.fills = [
            dict(plan_id="old", order_id="old", fee=D(90)),
            dict(plan_id="p", order_id="exit", side=-1, qty=D(".02"), fee=D("1"), px=D(99999)),
            dict(plan_id="p", order_id="exit", side=-1, qty=D(".02"), fee=D("1"), px=D(100001)),
        ]
        self.assertIn(
            "上轮多仓止损 触发价100000 成交均价100000 全程手续费2 此后标记较成交价400bp", text(s)
        )
        self.assertNotIn("距今", text(s))
        s.rounds[-1]["closed_ms"] = s.now
        s.now += 5 * 3600000
        self.assertIn("距今300分钟", text(s))
        s.gaps.add("Mark")
        self.assertIn("此后标记较成交价未知bp", text(s))
        s.rounds[-1]["reason"] = "FLAT"
        self.assertNotIn("上轮多仓止损", text(s))

    def test_legacy_model_does_not_advertise_strategy_fields(self):
        s = open_position()
        self.assertNotIn("PROTECT", project(s, [])["actions"])
        self.assertIn("硬止损锁定", text(s))
        self.assertNotIn("首仓≤", text(s))
