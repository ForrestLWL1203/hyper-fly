"""Versioned GTC decisions, actual paper fills and wakeups. No model or venue calls."""

from decimal import Decimal
from unittest import TestCase

from fly.decision.context import Frozen
from fly.decision.prompt import render
from fly.decision.wire import decode
from fly.market.model import canonical
from fly.runtime.session import LiveSession
from fly.store import Store
from fly.strategies import payload
from fly.wake.preview import chase_preview
from tests import test_decision_order_plan as plans
from tests import test_decision_protection as protection
from tests import test_entry_attention as attention
from tests.market.test_paper import T, book, gap, mark, trade
from tests.test_decision_protocol import reply
from tests.test_decision_wire import choice
from tests.test_runtime_session import Controlled


def gtc(px, qty="0.01", ttl=90000):
    return dict(execution="GTC", limit_px=str(px), qty=qty, rest_ttl_ms=ttl)


class GtcDecisionTests(TestCase):
    def setUp(self):
        self.case = plans.OrderPlanTests()
        self.addCleanup(self.case.doCleanups)

    def test_new_contract_only_and_explicit_resting_lifetime(self):
        row = reply(10, "OPEN", plan=plans.PLAN, **gtc(48000))
        self.case.paper([row])
        frozen, current = self.case.cuts[10]
        item = render(frozen)
        self.assertEqual(item["execution_plan"], 1)
        self.assertIn("单笔或分档自选", current)
        self.assertNotIn("优先考虑GTC", current)
        self.assertIn("止盈可不预挂", current)
        old_policy = frozen.facts
        old_policy["protocol"]["position_policy"] = 1
        original = render(Frozen(canonical(old_policy)))["messages"][-1]["content"]
        self.assertIn("优先考虑GTC", original)
        self.assertIn("最近1~2档", original)
        self.assertIn("未成交不收费", current)
        body = dict(row["reply"], id=item["id"])
        self.assertEqual(decode(choice(body), item), body)
        del body["rest_ttl_ms"]
        with self.assertRaisesRegex(ValueError, "MISSING_LEG"):
            decode(choice(body), item)

        # A prior dual-style frozen frame retains the old instructions and whitelist.
        old = frozen.facts
        del old["protocol"]["execution_plan"]
        legacy = render(Frozen(canonical(old)))
        self.assertNotIn("execution_plan", legacy)
        self.assertNotIn("GTC", legacy["messages"][-1]["content"])
        body = dict(row["reply"], id=legacy["id"])
        with self.assertRaisesRegex(ValueError, "MISSING_LEG"):
            decode(choice(body), legacy)
        body["execution"] = "ALO"
        self.assertEqual(decode(choice(body), legacy), body)

    def test_trade_gap_and_invalid_expiry_are_rejected(self):
        case = protection.ProtectionContractTests()
        self.addCleanup(case.doCleanups)
        for extra, quotes, expected in (
            ({}, (gap(3, "trade"),), "TRADE_GAP"),
            (
                dict(on_expiry=dict(action="IOC_REMAINDER", limit_px="48010", until_ms=T + 5000)),
                (), "INVALID_AUTH_WINDOW",
            ),
        ):
            with self.subTest(expected=expected):
                result, = case.paper(
                    reply(10, "OPEN", plan=plans.PLAN, **gtc(48000), **extra), quotes=quotes,
                )
                self.assertEqual((result["outcome"], result["reason"]), ("REJECTED", expected))
                self.assertFalse(case.state.orders)

    def test_preapproved_ioc_follows_confirmed_early_expiry(self):
        expiry = dict(action="IOC_REMAINDER", limit_px="48005", until_ms=T + 1000)
        state = self.case.paper([
            reply(10, "OPEN", plan=plans.PLAN, **gtc(48000, ttl=350), on_expiry=expiry),
        ])
        first, child = state.orders.values()
        self.assertEqual((first.status, first.filled), ("CANCELED", 0))
        self.assertEqual((child.execution, child.parent), ("IOC", first.order_id))
        self.assertIn("首仓执行结束 实成0.01000/0.01000BTC 含吃单0.01000", self.case.cuts[600][1])

    def test_resting_gtc_near_miss_previews_only_never_auto_chases(self):
        state = self.case.paper(
            [reply(10, "OPEN", plan=plans.PLAN, **gtc(48000))],
            book(150), book(175, "48050", "48051"), book(200, "48051", "48052"),
        )
        self.assertIn("挂单接近后跑开", self.case.cuts[200][1])
        self.assertIn("试吃0.01000@48052", self.case.cuts[200][1])
        order, = state.live()
        self.assertEqual((order.status, order.filled), ("RESTING", 0))

    def test_full_maker_fill_wins_cancel_race_and_wakes_once(self):
        state = self.case.paper(
            [
                reply(10, "OPEN", plan=plans.PLAN, **gtc(48000)),
                reply(250, "CANCEL", order_id="o1", review_after_cancel=True),
            ],
            trade(280, "race", "0.01", "48000"),
        )
        self.assertEqual(state.account.qty, Decimal("0.01"))
        wake, = self.case.cuts[280][0].facts["wake"]
        self.assertIn("首仓执行结束 实成0.01/0.01000BTC 含吃单0", wake)
        self.assertNotIn(290, self.case.cuts)

    def test_reprice_only_after_confirmed_cancellation_deducts_intervening_fill(self):
        visible = book(185, "48049", "48051")
        visible[2]["asks"].append(["48200", "1"])
        state = self.case.paper(
            [
                reply(10, "OPEN", plan=plans.PLAN),
                reply(220, "REDUCE", held=True, **gtc(48100, "0.006")),
                reply(400, "CANCEL", held=True, order_id="o2", review_after_cancel=True),
                reply(550, "REDUCE", held=True, replaces_order_id="o2", **gtc(48090, "0.004")),
            ],
            mark(185, "48050"), visible,
            (420, "trade", dict(tid="maker", px="48101", side="BUY", qty="0.002")),
            book(500, "48049", "48051"),
        )
        self.assertIn("撤单确认 已成0.002 实撤0.004", self.case.cuts[440][1])
        self.assertIn("replaces_order_id=o2", self.case.cuts[550][1])
        order, = state.live()
        self.assertEqual((order.origin, order.execution), ("REPLACE", "GTC"))
        self.assertEqual(Decimal(chase_preview(state, order.order_id)["fillable_btc"]), Decimal("0.004"))


class GtcAttentionTests(TestCase):
    def submit(self, cross):
        case = attention.EntryAttentionTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.feed(mark(0), book(0, sell_qty=cross))
        case.actor.pulse(T + 1)
        case.worker.answer("OPEN", plan=plans.PLAN, next_min=15, **gtc(48001))
        case.actor.pulse(T + 10)
        case.actor.pulse(T + 111)
        self.assertEqual(case.actor.state.plan.stop, 47500)
        return case

    def test_taker_then_maker_is_one_entry_one_wake_and_two_fee_roles(self):
        case = self.submit("0.004")
        self.assertEqual(len(case.worker.requests), 1)
        case.feed(trade(200, "maker", "0.006", "48000"))
        case.actor.pulse(T + 201)
        self.assertEqual(len(case.actor.state.orders), 1)
        prompt = case.worker.requests[-1]["messages"][-1]["content"]
        self.assertIn("GTC买0.01@48001 费0.1296027 taker0.004费0.0864018 maker0.006费0.0432009", prompt)
        case.next_prompt(200, "实成0.010/0.01000BTC 含吃单0.004")

    def test_full_cross_immediate_review(self):
        case = self.submit("1")
        self.assertFalse(case.actor.state.live())
        case.next_prompt(110, "实成0.01000/0.01000BTC 含吃单0.01000")

    def test_restart_revokes_remainder_before_overdue_top_up_and_retains_stop(self):
        case = self.submit("0.004")
        path = case.db.db.execute("PRAGMA database_list").fetchone()[2]
        case.db.close()
        case.db = self.enterContext(Store(path, compact=True))
        case.worker = Controlled(case.db)
        case.actor = LiveSession(
            case.db, case.worker, start_ms=T + 60000, payload=payload("aggressive"), resume=True,
        )
        case.feed(mark(60001), book(60001), trade(60002, "later", "0.006", "48000"))
        case.actor.pulse(T + 60003)
        self.assertFalse(case.actor.state.live())
        self.assertEqual(case.actor.state.account.qty, Decimal("0.004"))
        self.assertEqual(len(case.actor.state.orders), 1)
        self.assertEqual(len(case.worker.requests), 1)
        prompt = case.worker.requests[0]["messages"][-1]["content"]
        for text in ("恢复后复核", "标记止损47500", "多0.004 BTC", "逐笔断流禁ALO/GTC"):
            self.assertIn(text, prompt)
        case.actor.close(T + 60005)
        self.assertTrue(case.db.verify())

    def test_ninety_percent_cross_cancels_without_topping_up(self):
        case = self.submit("0.009")
        self.assertEqual(len(case.worker.requests), 1)
        case.actor.pulse(T + 141)
        self.assertFalse(case.actor.state.live())
        self.assertEqual(case.actor.state.account.qty, Decimal("0.009"))
        case.next_prompt(140, "实成0.009/0.01000BTC 含吃单0.009")

    def test_timeout_counts_initial_cross_and_top_up_but_excludes_maker_during_cancel(self):
        case = self.submit("0.004")
        for at in range(2000, 30001, 2000):
            case.feed(book(at), mark(at))
        case.feed(trade(30120, "late", "0.002", "48000"))
        case.actor.pulse(T + 30141)
        self.assertEqual(len(case.worker.requests), 1)
        child, = case.actor.state.live()
        self.assertEqual((child.execution, child.remaining), ("IOC", Decimal("0.004")))
        case.actor.pulse(T + 30241)
        self.assertEqual(case.actor.state.account.qty, Decimal("0.010"))
        case.next_prompt(30240, "实成0.01000/0.01000BTC 含吃单0.00800")
