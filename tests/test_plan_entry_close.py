"""A price touch and an observed HL bar close confer different permissions."""
import json
from decimal import Decimal
from unittest import TestCase
from unittest.mock import patch

from fly.decision.ledger import trigger_path
from fly.market.model import canonical
from fly.model import validate_entry_trigger
from fly.review.brief import window
from fly.review.prompt import render
from fly.store import Store
from tests.market.test_paper import T, book
from tests.test_mandate import admitted, liquid_until, prepared, push, short, tick_trade
from tests.test_plan_schedule import _PlanSession
from tests.test_planning import breakout


def retest(**extra):
    return dict(operator="<=", value="49420", close_tf="15m", then=["49490"], ttl_ms=1800000) | extra


def sale(**extra):
    return short() | dict(limit_px="49470", adds=[], no_add_reason="仅测试首仓",
                          trigger=retest(**extra))


class CloseEntryTests(TestCase):
    def arm(self, proposal, *, compact=False):
        # Initial snapshots and ledger start two seconds before a real UTC cut.
        with patch("tests.test_mandate.T", T - 2000), patch("tests.market.test_paper.T", T - 2000):
            store, cmd = admitted(self, compact=compact, plan=proposal)
        self.assertEqual(cmd["plan"]["mandate"]["conditions"]["entry"]["mode"], "CLOSE_THEN_TRADE")
        push(store, "Command", cmd)
        self.assertTrue(store.state.live()[0].awaiting_trigger)
        return store

    def test_close_retest_and_rejection_short_are_three_distinct_observations(self):
        store = self.arm(sale(then=["49490", "49480"], min_flow_pct=55), compact=True)
        tick_trade(store, "49412")
        tick_trade(store, "49498")
        self.assertEqual(store.state.live()[0].trigger_step, 0)
        tick_trade(store, "49420", delta=T - store.state.now - 1)
        # Checkpoint recovery cannot manufacture a second price or forget the close.
        store.close()
        store = self.enterContext(Store(self.db_path, compact=True))
        records = tick_trade(store, "49490")
        steps = [e for e in records if e["kind"] == "ENTRY_TRIGGER_STEP"]
        self.assertEqual([(e["step"], e["trade_ms"]) for e in steps], [(1, T - 1), (2, T)])
        self.assertEqual((steps[0]["close_tf"], steps[0]["end_ms"]), ("15m", T))
        self.assertEqual(store.state.live()[0].trigger_step, 2)
        tick_trade(store, "49479")
        tick_trade(store, "49479", flow=["8", "2"])
        self.assertTrue(store.state.live()[0].awaiting_trigger)
        tick_trade(store, "49479", flow=["4", "6"])
        self.assertIsNotNone(store.state.live()[0].triggered_ms)
        self.assertFalse(store.state.fills)
        push(store, "Book", book(1, "49478", "49480")[2])
        push(store, delta=100)
        self.assertEqual(store.state.account.qty, Decimal("-0.04"))
        self.assertEqual(store.state.plan.stop, Decimal("50700"))
        self.assertEqual(len(store.state.fills), 1)
        self.assertEqual(sum(o.remaining for o in store.state.live() if o.reduce_only), Decimal("0.04"))
        self.assertTrue(store.verify())

    def test_intrabar_break_and_reclaim_cannot_arm_even_after_a_later_touch(self):
        store = self.arm(sale())
        tick_trade(store, "49400")
        tick_trade(store, "49421", delta=T - store.state.now - 1)
        records = tick_trade(store, "49390")
        self.assertFalse(next(r for r in records if r["kind"] == "ENTRY_CLOSE_CHECK")["matched"])
        tick_trade(store, "49490")
        order, = store.state.live()
        self.assertEqual(order.trigger_step, 0)
        self.assertTrue(order.awaiting_trigger)
        self.assertFalse(store.state.fills)
        self.assertTrue(store.verify())

    def test_upside_close_then_pullback_with_separate_invalidation_clock(self):
        trigger = retest(operator=">=", value="49550", then=["49500"], close_tf="1h")
        store = self.arm(breakout(trigger=trigger))
        tick_trade(store, "49552", delta=T - store.state.now - 1)
        tick_trade(store, "49560")
        self.assertEqual(store.state.live()[0].trigger_step, 1)
        tick_trade(store, "49499")
        push(store, "Book", book(1, "49498", "49500")[2])
        push(store, delta=100)
        self.assertEqual(store.state.account.qty, Decimal("0.04"))
        self.assertEqual(store.state.plan.mandate["close_ms"], T + 300000)
        self.assertTrue(store.verify())

    def test_unobserved_close_or_gap_cannot_authorize_a_trade(self):
        for gap in (True, False):
            with self.subTest(gap=gap):
                store = self.arm(sale())
                if gap:
                    tick_trade(store, "49415")
                    push(store, "Gap", dict(stream="Trade", active=True))
                tick_trade(store, "49491", delta=T - store.state.now)
                self.assertFalse(store.state.live() or store.state.fills)
                self.assertTrue(store.verify())

    def test_invalidation_at_same_cut_wins_over_retest(self):
        store = self.arm(breakout(trigger=retest(close_tf="5m")))
        tick_trade(store, "49299", delta=T - store.state.now - 1)
        tick_trade(store, "49490")
        self.assertFalse(store.state.live() or store.state.fills)
        self.assertTrue(store.verify())

    def test_retest_exactly_at_expiry_cannot_rearm(self):
        store = self.arm(sale(ttl_ms=60000))
        order, = store.state.live()
        tick_trade(store, "49420", delta=T - store.state.now - 1)
        tick_trade(store, "49435")
        self.assertEqual(store.state.live()[0].trigger_step, 1)
        push(store, "Mark", dict(mark="49499"))
        push(store, "Book", book(store.state.seq, "49498", "49500")[2])
        liquid_until(store, order.valid_until_ms)
        tick_trade(store, "49490", delta=order.valid_until_ms - store.state.now)
        self.assertFalse(store.state.live() or store.state.fills)
        self.assertEqual(store.state.orders[order.order_id].reason, "TRIGGER_EXPIRED")
        self.assertTrue(store.verify())

    def test_recovered_first_bar_can_be_followed_by_a_valid_break(self):
        store = self.arm(sale(close_tf="5m"))
        tick_trade(store, "49418")
        tick_trade(store, "49450", delta=T - store.state.now - 1)
        tick_trade(store, "49490")
        self.assertEqual(store.state.live()[0].trigger_step, 0)
        end = T + 300000
        push(store, "Mark", dict(mark="49499"))
        push(store, "Book", book(store.state.seq, "49498", "49500")[2])
        liquid_until(store, end)
        tick_trade(store, "49419", delta=end - store.state.now - 1)
        tick_trade(store, "49490")
        self.assertEqual(store.state.live()[0].triggered_ms, end)
        self.assertTrue(store.verify())

    def test_confirmation_must_be_explicit_possible_and_plan_only(self):
        with self.assertRaises(ValueError):
            validate_entry_trigger(retest())
        self.assertEqual(trigger_path(retest()), "15m收盘≤$49420→逐笔≥$49490")
        inputs = prepared(self)
        for trigger in (retest(close_tf="1m"), retest(close_tf=None), retest(then=[]),
                        {k: v for k, v in retest().items() if k != "then"},
                        dict(zone=["49421", "49430"], ttl_ms=600000, close_tf="5m"),
                        retest(ttl_ms=900000), retest(value="49501")):
            with self.subTest(trigger=trigger):
                session = inputs.start()
                p = dict(sale(), trigger=trigger, id=session.id)
                result = session.submit(canonical(p), inputs)
                self.assertNotEqual(result["status"], "PROPOSED")
                self.assertFalse(result["authorized"])
                self.assertFalse(inputs.store.state.live())


class CloseSessionTests(_PlanSession):
    def setUp(self):
        self.start_ms = T - 2000
        for name in ("tests.test_plan_schedule.T", "tests.market.test_paper.T"):
            self.enterContext(patch(name, self.start_ms))
        super().setUp()

    def test_only_one_model_request_to_execution_and_review_knows_which_step(self):
        self.answer(10, **sale(then=["49490", "49480"]))
        self.assertTrue(self.actor.state.live()[0].awaiting_trigger)
        self.tick(1850, 49418)
        self.tick(2050, 49440)
        self.tick(2110, 49490)
        report = window(self.db, preview=True, start_ms=self.start_ms)
        case, = report["plan_cases"]
        self.assertEqual((case["trigger_step"], case["status"]), (2, "AWAITING_TRIGGER"))
        last = case["last_entry_close"]
        self.assertTrue(last["matched"])
        self.assertEqual(last["end_ms"], T)
        self.assertEqual(Decimal(last["observed"]), Decimal("49418"))
        body = json.loads(render(report)["messages"][1]["content"])
        self.assertEqual(body["plan_cases"][0]["trigger_step"], 2)
        self.assertFalse(self.actor.state.fills)
        self.tick(2210, 49480)
        self.tick(2280, 49480)
        self.actor.pulse(T + 320)
        self.assertEqual(self.actor.state.account.qty, Decimal("-0.04"))
        self.assertEqual(len(self.calls), 1)
        self.actor.pulse(T + 1500)
        self.assertEqual([r["attribution"]["purpose"] for r in self.calls], ["PLAN", "HOLD"])
        self.assertEqual(self.calls[-1]["management"]["reason"], "ENTRY")
        self.actor.close(T + 1501)
        self.assertTrue(self.db.verify())
