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
from tests.market.test_paper import T, book, line
from tests.test_mandate import admitted, liquid_until, prepared, push, short, tick_trade
from tests.test_plan_schedule import _PlanSession
from tests.test_planning import breakout


def retest(**extra):
    return dict(operator="<=", value="49420", close_tf="15m", then=["49490"], ttl_ms=1800000) | extra


def sale(**extra):
    return short() | dict(limit_px="49470", adds=[], no_add_reason="仅测试首仓",
                          trigger=retest(**extra))


class CloseEntryTests(TestCase):
    def test_auto_retest_has_its_own_bound_and_keeps_close_flow_and_return_strict(self):
        proposal = sale(then=["49490", "49450"], min_flow_pct=55) | dict(limit_px="AUTO")
        store = self.arm(proposal, compact=True)
        o = store.state.live()[0]
        self.assertEqual(o.trigger["value"], "49420")
        self.assertEqual(o.trigger["then"], ["49481", "49450"])
        self.assertEqual(o.limit_px, Decimal("49441"))
        tick_trade(store, "49420", delta=T - store.state.now - 1)
        tick_trade(store, "49480")
        self.assertEqual(store.state.live()[0].trigger_step, 1)
        tick_trade(store, "49481")
        tick_trade(store, "49451", flow=["4", "6"])
        tick_trade(store, "49450", flow=["46", "54"])
        self.assertEqual(store.state.live()[0].trigger_step, 2)
        tick_trade(store, "49450", flow=["45", "55"])
        push(store, "Book", book(1, "49441", "49442")[2])
        push(store, delta=100)
        self.assertEqual(store.state.account.qty, Decimal("-0.04"))
        self.assertTrue(store.verify())

    def test_already_below_does_not_prove_a_close(self):
        proposal = sale(value="49500", then=["49550", "49510"]) | dict(limit_px="AUTO")
        store = self.arm(proposal)
        self.assertEqual(store.state.live()[0].trigger_step, 0)
        tick_trade(store, "49501", delta=T - store.state.now - 1)
        tick_trade(store, "49550")
        self.assertEqual(store.state.live()[0].trigger_step, 0)
        self.assertTrue(store.verify())

    def arm(self, proposal, *, compact=False):
        # Initial snapshots and ledger start two seconds before a real UTC cut.
        with patch("tests.test_mandate.T", T - 2000), patch("tests.market.test_paper.T", T - 2000):
            store, cmd = admitted(self, compact=compact, plan=proposal)
        mode = "CLOSE" if proposal["trigger"].get("on_close") else "CLOSE_THEN_TRADE"
        self.assertEqual(cmd["plan"]["mandate"]["conditions"]["entry"]["mode"], mode)
        push(store, "Command", cmd)
        self.assertTrue(store.state.live()[0].awaiting_trigger)
        return store

    def test_explicit_close_only_short_never_needs_a_rebound_or_a_second_call(self):
        proposal = sale(on_close=True, min_flow_pct=55)
        del proposal["trigger"]["then"]
        proposal["limit_px"] = "49400"
        store = self.arm(proposal, compact=True)
        tick_trade(store, "49415", delta=T - store.state.now - 1)
        self.assertTrue(store.state.live()[0].awaiting_trigger)
        records = tick_trade(store, "49413", flow=["4", "6"])
        self.assertEqual([e["kind"] for e in records].count("ENTRY_TRIGGERED"), 1)
        self.assertFalse(store.state.fills)
        push(store, "Book", book(1, "49410", "49412")[2])
        push(store, delta=100)
        self.assertEqual(store.state.account.qty, Decimal("-0.04"))
        self.assertEqual(store.state.plan.stop, Decimal("50700"))
        self.assertTrue(store.verify())

    def test_close_only_flow_must_match_on_confirmation_not_a_later_print(self):
        proposal = sale(on_close=True, min_flow_pct=55)
        del proposal["trigger"]["then"]
        proposal["limit_px"] = "49400"
        store = self.arm(proposal)
        tick_trade(store, "49415", delta=T - store.state.now - 1)
        tick_trade(store, "49413", flow=["9", "1"])
        tick_trade(store, "49410", flow=["1", "9"])
        self.assertTrue(store.state.live()[0].awaiting_trigger)
        self.assertEqual(store.state.live()[0].trigger_step, 0)
        self.assertTrue(store.verify())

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

    def test_brief_transport_reconnect_waits_for_fresh_prints_and_original_close(self):
        store = self.arm(sale(), compact=True)
        expiry = store.state.live()[0].valid_until_ms
        tick_trade(store, "49415")
        for stream in ("Book", "Trade", "Mark"):
            push(store, "Gap", dict(stream=stream, active=True, transport="CONNECTIONCLOSEDOK"))
        push(store, "Gap", dict(stream="Trade", active=True, transport="PRECONNECT_TRADES"))
        self.assertIn("entry_pause", store.state.plan.mandate)
        self.assertNotIn("entry_close", store.state.plan.mandate)
        push(store, "Gap", dict(stream="Trade", active=False))
        tick_trade(store, "49415")
        self.assertIn("entry_pause", store.state.plan.mandate)
        push(store, "Mark", dict(mark="49499"))
        push(store, "Book", book(1, "49498", "49500")[2])
        records = tick_trade(store, "49415")
        self.assertIn("ENTRY_RESUMED", [e["kind"] for e in records])
        self.assertEqual(store.state.live()[0].valid_until_ms, expiry)
        self.assertFalse(store.state.fills)
        tick_trade(store, "49490", delta=T - store.state.now)
        self.assertIsNotNone(store.state.live()[0].triggered_ms)
        self.assertTrue(store.verify())

    def test_reconnect_cannot_cross_close_or_preserve_a_half_triggered_path(self):
        for half in (False, True):
            with self.subTest(half=half):
                store = self.arm(sale())
                tick_trade(store, "49415")
                if half:
                    tick_trade(store, "49450", delta=T - store.state.now)
                    self.assertEqual(store.state.live()[0].trigger_step, 1)
                push(store, "Gap", dict(stream="Book", active=True, transport="CONNECTIONCLOSEDOK"))
                if not half:
                    push(store, delta=T - store.state.now)
                self.assertFalse(store.state.live() or store.state.fills)
                self.assertTrue(store.verify())

    def test_repeated_disconnects_cannot_extend_pause_or_override_invalidation(self):
        for invalid in (True, False):
            with self.subTest(invalid=invalid):
                store, cmd = admitted(self, plan=sale())
                push(store, "Command", cmd)
                for stream in ("Book", "Mark", "Trade"):
                    push(store, "Gap", dict(stream=stream, active=True, transport="CONNECTIONCLOSEDOK"))
                deadline = store.state.plan.mandate["entry_pause"]["until"]
                push(store, "Gap", dict(stream="Trade", active=True, transport="PRECONNECT_TRADES"), delta=50)
                self.assertEqual(store.state.plan.mandate["entry_pause"]["until"], deadline)
                if invalid:
                    push(store, "Mark", dict(mark="50301"))
                else:
                    push(store, delta=deadline-store.state.now)
                self.assertFalse(store.state.live() or store.state.fills or store.state.plan)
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

    def test_last_print_may_cross_receipt_clock_before_shared_close_is_sealed(self):
        trigger = dict(operator=">=", value="49510", close_tf="5m", on_close=True,
                       ttl_ms=600000, min_flow_pct=55)
        for last, outcome in (("49499", "waiting"), ("49511", "triggered"), ("49299", "invalid")):
            with self.subTest(last=last):
                store = self.arm(breakout(trigger=trigger, limit_px="49520", stop_mark_px="49200"), compact=True)
                tick_trade(store, "49512", delta=T - store.state.now - 563)
                # A wall-clock pulse precedes the final sequenced trade, received 282 ms late.
                push(store, delta=T - store.state.now)
                store.close()
                store = self.enterContext(Store(self.db_path, compact=True))
                push(store, "Trade", dict(tid="tail", coin="BTC", block_time=T - 74,
                                          aggressor="BUY", px=last, qty="0.01"), delta=208)
                self.assertTrue(store.state.live()[0].awaiting_trigger)
                records = tick_trade(store, "49516", flow=["6", "4"])
                if outcome == "invalid":
                    self.assertFalse(store.state.live() or store.state.fills)
                    self.assertTrue(any(row.get("reason") == "CLOSE" for row in records))
                else:
                    check, = [row for row in records if row["kind"] == "ENTRY_CLOSE_CHECK"]
                    self.assertEqual((check["observed"], check["trade_ms"]), (Decimal(last), T - 74))
                    self.assertEqual(store.state.live()[0].awaiting_trigger, outcome == "waiting")
                    self.assertEqual(store.state.plan.mandate["close_ms"], T + 300000)
                self.assertTrue(store.verify())

    def test_stale_and_out_of_order_print_still_revoke(self):
        for stale in (False, True):
            with self.subTest(stale=stale):
                store = self.arm(breakout(trigger=retest(close_tf="5m")))
                tick_trade(store, "49420", delta=T - store.state.now - 500)
                push(store, "Mark", dict(mark="49499"), delta=T - store.state.now)
                push(store, "Book", book(1, "49498", "49500")[2])
                if stale:
                    push(store, delta=store.state.config.stale_ms - 1)
                push(store, "Trade", dict(tid="bad", coin="BTC", block_time=T - (74 if stale else 501),
                                          aggressor="SELL", px="49410", qty="0.01"))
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
                        retest(on_close=True), retest(on_close=False),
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

    def test_a_required_close_cannot_also_invalidate_the_plan(self):
        inputs = prepared(self)
        session = inputs.start()
        proposal = sale(operator=">=", value="50300", close_tf="1h", then=["49490"])
        proposal.update(id=session.id, invalidation=dict(ref="1h.high", confirm="CLOSE"))
        result = session.submit(canonical(proposal), inputs)
        self.assertEqual(result["issue"]["reason"], "ENTRY_CLOSE_CONFLICT")
        self.assertFalse(result["authorized"])


class CloseSessionTests(_PlanSession):
    def setUp(self):
        self.start_ms = T - 2000
        for name in ("tests.test_plan_schedule.T", "tests.market.test_paper.T"):
            self.enterContext(patch(name, self.start_ms))
        super().setUp()

    def test_live_transport_gap_pauses_instead_of_canceling_the_order(self):
        self.answer(10, **sale())
        self.tick(100)
        for ms, stream, active, reason in (
                (150, "book", True, "CONNECTIONCLOSEDOK"),
                (151, "trade", True, "CONNECTIONCLOSEDOK"),
                (152, "context", True, "CONNECTIONCLOSEDOK"),
                (500, "book", False, "RESUMED"),
                (501, "trade", True, "PRECONNECT_TRADES"),
                (502, "context", False, "RESUMED"),
                (650, "trade", False, "RESUMED")):
            row = line(ms, "gap", dict(stream=stream, active=active, reason=reason), exchange_ms=None)
            self.actor.add(row)
        self.tick(900)
        self.tick(1100)
        events = [e["kind"] for e in self.db.records()]
        self.assertEqual(events.count("ENTRY_PAUSED"), 1)
        self.assertEqual(events.count("ENTRY_RESUMED"), 1)
        self.assertEqual(len(self.calls), 1)
        self.assertTrue(self.actor.state.live()[0].awaiting_trigger)
        self.actor.close(self.start_ms + 1200)
        self.assertTrue(self.db.verify())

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
