"""Isolated plan-mode actor. Real paper reducer, receipt journal and controlled model."""
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fly.market.candles import HOUR, MINUTE, WINDOW_MS
from fly.market.model import canonical, digest
from fly.models import gateway
from fly.models.catalog import load
from fly.review.brief import window
from fly.runtime.session import LiveSession
from fly.runtime.worker import Completion
from fly.store import Store
from fly.strategies import payload
from tests.market.test_paper import T, book, mark, settlement, stream, trade
from tests.test_planning import decline, pullback, breakout
from tests.test_runtime_session import Controlled


class _PlanSession(TestCase):
    options = {}

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(Store(root / "paper.sqlite", compact=True))
        self.start(0)
        self.tick(0)

    def start(self, ms):
        self.worker = Controlled(self.db)
        self.actor = LiveSession(self.db, self.worker, start_ms=T + ms, resume=bool(ms),
                                 payload=payload("aggressive"), plan_mode=True, **self.options)
        original = self.actor.market.snapshot

        def snapshot(now):
            data = original(now)
            windows = data["venues"]["hl"]["candles"]["windows"]
            for tf, low, high in (("5m", "49300", "49490"), ("15m", "49200", "49600"),
                                  ("1h", "48300", "50300"), ("4h", "47500", "51200")):
                span = WINDOW_MS[tf]
                windows[tf]["closed"] = dict(open_ms=(now // span - 1) * span, coverage="complete",
                                             open="49410", high=high, low=low, close="49450", volume="1")
            data["snapshot_id"] = digest({k: v for k, v in data.items() if k != "snapshot_id"})
            return data
        self.enterContext(patch.object(self.actor.market, "snapshot", snapshot))

    def tick(self, ms, px=49499):
        for row in stream(mark(ms, str(px)), book(ms, str(px-1), str(px+1)),
                          trade(ms, str(ms), "0.2", str(px))):
            self.actor.add(row)
        self.actor.pulse(T + ms + 1)

    @property
    def calls(self):
        return self.worker.requests

    def answer(self, ms, **proposal):
        item = self.calls[-1]
        cid = gateway._validate(item)
        content = canonical(dict(id=item["proposal_id"], **proposal))
        choice = dict(finish_reason="stop", message=dict(role="assistant", content=content))
        status, action = gateway._interpret(item, choice, {}, T + ms - self.actor.pending.at, ())
        self.assertEqual((status, action), ("CANDIDATE", proposal["action"]))
        self.worker.ready = Completion(cid, status, choice)
        self.actor.pulse(T + ms)
        self.actor.pulse(T + ms + 1)


class OnlineDeadlineTests(_PlanSession):
    options = dict(timeout_ms=load()[1]["deepseek"].timeout_ms)

    def test_break_during_inference_uses_delivery_depth_before_any_other_call(self):
        for ms in range(2000, 108_001, 2000):
            self.tick(ms)
        self.tick(109_021, 49457)
        for row in stream(book(109_145, "49456", "49457")):
            self.actor.add(row)
        self.actor.pulse(T + 109_146)
        self.answer(109_421, **breakout(
            direction="SHORT", leverage=10, limit_px="49416", stop_mark_px="49586",
            ttl_ms=self.calls[0]["default_ttl_ms"], anchor="5m.low",
            invalidation=dict(ref="5m.high", confirm="CLOSE"),
            targets=[dict(limit_px="49136", execution="GTC", share_bps=10000)],
            trigger=dict(operator="<=", value="49464", ttl_ms=180000)))
        self.assertEqual(self.actor.state.live()[0].triggered_ms, T + 109_421)
        self.actor.pulse(T + 109_522)
        s = self.actor.state
        self.assertEqual((s.account.qty, s.account.cost), (Decimal("-0.04"), Decimal("1978.24")))
        self.assertEqual(s.plan.stop, Decimal("49586"))
        self.assertEqual(len(self.calls), 1)
        self.actor.pulse(T + 110_800)
        self.assertEqual([row["attribution"]["purpose"] for row in self.calls], ["PLAN", "HOLD"])
        self.actor.close(T + 110_810)
        self.assertTrue(self.db.verify())

    def test_slow_plan_and_supplement_share_the_original_deadline(self):
        item = self.calls[0]
        self.assertEqual(item["timeout_ms"], 120_000)
        ttl = item["default_ttl_ms"]
        self.assertIn(f"顶层ttl_ms通常照填{ttl}", item["messages"][0]["content"])
        for ms in range(2000, 70_001, 2000):
            self.tick(ms)
        self.answer(70_010, **pullback(action="PREVIEW", ttl_ms=ttl))
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.actor.pending.deadline, T + 120_000)
        for ms in range(72_000, 120_000, 2000):
            self.tick(ms)
        self.answer(119_999, **pullback(ttl_ms=ttl))
        self.assertTrue(self.actor.state.plan.mandate)
        self.actor.close(T + 120_200)
        self.assertTrue(self.db.verify())

    def test_late_plan_cannot_open_at_the_deadline(self):
        for ms in range(2000, 120_000, 2000):
            self.tick(ms)
        self.answer(120_000, **pullback(ttl_ms=self.calls[0]["default_ttl_ms"]))
        self.assertFalse(self.actor.state.plan)
        self.assertFalse(self.actor.state.orders)
        self.assertIn("REPLY_TIMEOUT", [log["result"].get("reason")
                                       for _, log in self.db.decision_log() if "result" in log])
        self.actor.close(T + 120_100)


class PlanSessionTests(_PlanSession):
    def test_single_price_with_complete_flow_uses_the_delivery_cut(self):
        original = self.actor.market.snapshot

        def snapshot(now):
            data = original(now)
            window = data["venues"]["hl"]["flow"]["seconds"]["300"]
            window.update(full_history=True, buy_btc=Decimal("6"), sell_btc=Decimal("4"))
            data["snapshot_id"] = digest({k: v for k, v in data.items() if k != "snapshot_id"})
            return data

        with patch.object(self.actor.market, "snapshot", snapshot):
            self.answer(10, **breakout(trigger=dict(operator=">=", value="49495",
                                                     min_flow_pct=60, ttl_ms=60000)))
        self.actor.pulse(T + 120)
        self.assertEqual(self.actor.state.account.qty, Decimal("0.04"))
        self.assertEqual(self.actor.state.plan.mandate["trade_stamp"]["flow5"], ["6", "4"])
        self.assertEqual(len(self.calls), 1)
        self.actor.close(T + 121)
        self.assertTrue(self.db.verify())

    def test_incomplete_or_rounded_flow_must_not_authorize_a_fill(self):
        original = self.actor.market.snapshot

        def snapshot(now):
            data = original(now)
            window = data["venues"]["hl"]["flow"]["seconds"]["300"]
            window.update(full_history=True, buy_btc=Decimal("5.99999"), sell_btc=Decimal("4.00001"),
                          buy_pct=Decimal("60"))
            data["snapshot_id"] = digest({k: v for k, v in data.items() if k != "snapshot_id"})
            return data

        with patch.object(self.actor.market, "snapshot", snapshot):
            self.answer(10, **breakout(trigger=dict(operator=">=", value="49495",
                                                     min_flow_pct=60, ttl_ms=60000)))
        self.actor.pulse(T + 120)
        self.assertTrue(self.actor.state.live()[0].awaiting_trigger)
        self.assertFalse(self.actor.state.fills)
        self.actor.close(T + 121)
        self.assertTrue(self.db.verify())

    def test_flat_zero_settlement_preserves_one_authorization_and_frozen_context(self):
        original = self.actor.state.version
        for row in stream(settlement(20, 0)):
            self.actor.add(row)
        self.actor.pulse(T + 21)
        current = self.actor.state.version
        self.assertGreater(current, original)
        self.answer(30, **pullback(anchor={"ref": "1h.low"}, limit_px="AUTO"))
        self.assertEqual(len(self.calls), 1)
        m = self.actor.state.plan.mandate
        self.assertEqual(m["funding_version"], current)
        self.assertEqual(m["context"]["account_version"], original)
        self.assertEqual(m["proposal"]["anchor"], "1h.low")
        self.actor.pulse(T + 135)
        self.assertEqual(self.actor.state.account.qty, Decimal("0.04"))
        self.actor.close(T + 140)
        self.assertTrue(self.db.verify())

    def test_zero_settlement_during_preview_does_not_replace_final_permission(self):
        for row in stream(settlement(20, 0)):
            self.actor.add(row)
        self.actor.pulse(T + 21)
        self.answer(30, **pullback(action="PREVIEW"))
        self.assertFalse(self.actor.state.live())
        self.assertEqual(len(self.calls), 2)
        self.answer(40, **pullback())
        self.actor.pulse(T + 150)
        self.assertEqual(self.actor.state.account.qty, Decimal("0.04"))
        self.actor.close(T + 151)
        self.assertTrue(self.db.verify())

    def test_tiny_funding_rate_stays_fixed_point_through_delivery(self):
        original = self.actor.market.snapshot

        def snapshot(now):
            data = original(now)
            hl = data["venues"]["hl"]
            hl["health"]["funding"] = {"status": "ok"}
            hl["context"]["funding"] = Decimal("0.000000761")
            data["snapshot_id"] = digest({k: v for k, v in data.items() if k != "snapshot_id"})
            return data

        with patch.object(self.actor.market, "snapshot", snapshot):
            self.answer(10, **breakout())
        self.assertEqual(self.actor.state.plan.mandate["context"]["funding_rate"], "0.000000761")
        self.actor.close(T + 25)
        self.assertTrue(self.db.verify())

    def test_due_scan_overlapping_unfilled_trigger_waits_only_until_expiry(self):
        self.answer(10, **breakout(trigger=dict(operator="<=", value="49420", ttl_ms=60000)))
        self.actor.plan_run.clock.scan = T + MINUTE - 500
        for ms in range(2000, MINUTE, 2000):
            self.tick(ms)
        self.tick(MINUTE - 500)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.actor.plan_run.clock.scan, T + MINUTE - 500)
        self.assertEqual(self.actor.plan_run.clock.next_due_ms, T + MINUTE + 10)
        self.tick(MINUTE + 12)
        self.tick(MINUTE + 20)
        self.assertEqual(len(self.calls), 2)
        self.assertIn("TRIGGER_EXPIRED", self.calls[-1]["messages"][-1]["content"])
        self.actor.close(T + MINUTE + 25)
        self.assertTrue(self.db.verify())

    def test_bad_trigger_explains_the_invalid_step_without_arming(self):
        self.answer(10, **breakout(trigger=dict(operator="<=", value=49420, then=[49410], ttl_ms=60000)))
        log = self.actor.log
        self.assertEqual(log["result"]["reason"], "INVALID_ENTRY_TRIGGER")
        self.assertIn("严格反向", log["result"]["notes"]["why"])
        self.assertFalse(self.actor.state.plan)
        self.assertEqual(len(self.calls), 1)
        self.actor.close(T + 25)

    def test_next_scheduled_plan_sees_expired_authorization_and_actual_steps(self):
        self.answer(10, **breakout(trigger=dict(operator="<=", value=49420, then=[49490], ttl_ms=60000)))
        self.tick(100, 49415)
        self.tick(61000)
        self.assertFalse(self.actor.state.plan)
        self.assertEqual(len(self.calls), 1)
        self.tick(HOUR)
        self.assertEqual(len(self.calls), 2)
        facts = self.calls[-1]["messages"][-1]["content"]
        self.assertIn("原授权≤$49420→≥$49490，已达1/2", facts)
        self.assertIn("未成交，授权已结束", facts)
        self.actor.close(T + HOUR + 5)
        self.assertTrue(self.db.verify())

    def test_short_better_fill_fits_cap_without_a_second_decision(self):
        self.answer(10, **pullback(
            direction="SHORT", anchor="1h.high", invalidation=dict(ref="1h.high", confirm="MARK"),
            qty="0.10101", limit_px="49500", stop_mark_px="50300", adds=[], no_add_reason="不摊平",
            targets=[dict(execution="GTC", limit_px="48600", share_bps=10000)],
            trigger=dict(operator=">=", value="49530", ttl_ms=600000)))
        state = self.actor.state
        self.assertTrue(state.plan)
        self.assertEqual(state.plan.mandate["proposal"]["qty"], "0.09940")
        report = next(log["planning"] for _, log in self.db.decision_log() if "planning" in log)
        self.assertEqual(report["sizing"]["reason"], "SHORT_PRICE_RESERVE")
        self.tick(100, 49540)
        self.tick(170, 49541)
        self.actor.pulse(T + 201)
        state = self.actor.state
        self.assertEqual(state.account.qty, Decimal("-0.09940"))
        self.assertLessEqual(state.plan.opening_notional, 5000)
        self.assertEqual(state.plan.stop, 50300)
        self.assertEqual(len(self.calls), 1)
        self.actor.pulse(T + 1500)
        self.assertEqual([c["attribution"]["purpose"] for c in self.calls], ["PLAN", "HOLD"])
        self.actor.close(T + 1501)
        self.assertTrue(self.db.verify())

    def test_half_hour_wait_and_restart_do_not_replan(self):
        self.answer(10, action="WAIT", intent="NO_SETUP", why="无新增依据")
        self.actor.close(T + 20)
        self.start(100)
        self.tick(200)
        self.tick(HOUR // 2 - 1)
        self.assertEqual(len(self.calls), 0)
        self.tick(HOUR // 2)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["attribution"]["purpose"], "PLAN")
        self.actor.close(T + HOUR // 2 + 2)
        self.assertTrue(self.db.verify())

    def test_supplement_and_entry_are_each_one_call(self):
        self.answer(10, **pullback(action="PREVIEW"))
        self.assertEqual(len(self.calls), 2)
        self.assertFalse(self.actor.state.plan)
        self.assertEqual(self.calls[0]["proposal_id"], self.calls[1]["proposal_id"])
        self.answer(20, **pullback())
        self.actor.pulse(T + 2000)
        self.assertTrue(self.actor.state.account.qty)
        self.assertEqual([c["attribution"]["purpose"] for c in self.calls],
                         ["PLAN", "SUPPLEMENT", "HOLD"])
        self.assertTrue(self.actor.state.plan.mandate)
        self.assertEqual(self.actor.state.plan.mandate["request_hash"], self.calls[1]["message_hash"])
        self.actor.close(T + 2001)
        self.assertTrue(self.db.verify())

    def test_zero_fill_expiry_never_asks_for_renewal(self):
        self.answer(10, **breakout())
        self.assertTrue(self.actor.state.plan)
        self.tick(25 * MINUTE)
        self.assertFalse(self.actor.state.plan)
        self.assertEqual(len(self.calls), 1)
        self.actor.close(T + 25 * MINUTE + 5)

    def test_trigger_goes_directly_to_paper_fill_before_notification(self):
        self.answer(10, **breakout(trigger=dict(operator="<=", value="49420", ttl_ms=600000)))
        self.tick(100, 49419)
        self.tick(170, 49418)
        self.actor.pulse(T + 201)
        self.assertTrue(self.actor.state.account.qty)
        self.assertEqual(len(self.calls), 1)
        self.actor.pulse(T + 1500)
        self.assertEqual([row["attribution"]["purpose"] for row in self.calls], ["PLAN", "HOLD"])
        self.assertEqual(self.calls[-1]["management"]["reason"], "ENTRY")
        self.actor.close(T + 1501)
        self.assertTrue(self.db.verify())

    def open(self, **changes):
        self.answer(10, **pullback(**changes))
        self.actor.pulse(T + 1200)
        self.assertEqual(self.calls[-1]["management"]["reason"], "ENTRY")
        self.assertEqual(self.actor.state.plan.started_ms, T + 110)
        self.worker.answer("WAIT", plan_state="valid", next_min=3)
        self.actor.pulse(T + 1300)
        self.actor.pulse(T + 1301)
        self.assertEqual(self.actor.log["result"]["outcome"], "ACCEPTED")

    def tp(self, ms, amount="0.05"):
        row = trade(ms, "tp" + str(ms), amount, "50301")
        row[-1]["side"] = "BUY"
        for packet in stream(row):
            self.actor.add(packet)
        self.actor.pulse(T + ms + 40)

    def test_new_close_evidence_once_no_rolling_subscription(self):
        for ms in (10, 5 * MINUTE + 10):
            self.answer(ms, **decline("等待完整收盘确认", blocker="EVIDENCE",
                                      change="下一根收盘能识别新支撑", await_close="5m"))
            self.tick(ms - 10 + 5 * MINUTE)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.actor.plan_run.clock.counts["EARLY_NOT_RENEWED"], 1)
        self.tick(65 * MINUTE)
        self.assertEqual(len(self.calls), 3)
        self.actor.close(T + 65 * MINUTE + 10)

    def test_protected_entry_and_full_close_share_next_plan(self):
        self.open()
        self.tick(1500, 50299)
        self.assertEqual(len(self.calls), 2)
        self.tp(1600)
        self.tick(1800, 50301)
        self.assertFalse(self.actor.state.plan)
        self.assertEqual(len(self.calls), 3)
        close = self.calls[-1]
        self.assertEqual(close["attribution"]["purpose"], "CLOSE")
        self.assertEqual(close["attribution"]["roles"], ["PLAN"])
        body = close["messages"][-1]["content"]
        for text in ("TAKE_PROFIT", "30.8072", "1.1928", "49500", "50300", "PULLBACK"):
            self.assertIn(text, body)
        self.answer(1900, action="WAIT", intent="NO_SETUP", why="暂不重入")
        self.tick(2000)
        self.assertEqual(len(self.calls), 3)
        self.tick(HOUR + 2000)
        self.assertIn("暂不重入", self.calls[-1]["messages"][-1]["content"])
        self.actor.close(T + HOUR + 2100)
        self.assertTrue(self.db.verify())

    def test_close_before_first_notification_swallows_entry(self):
        self.answer(10, **pullback())
        self.tick(350, 50299)
        self.tp(400)
        self.tick(500, 50301)
        self.actor.pulse(T + 1500)
        self.assertEqual([c["attribution"]["purpose"] for c in self.calls], ["PLAN", "CLOSE"])
        self.actor.close(T + 1501)

    def test_operator_exit_is_report_only(self):
        self.open()
        st = self.actor.state
        self.actor.control("close", T + 1500, request=dict(
            action="MANUAL_CLOSE", account_version=st.version, plan_id=st.plan.plan_id))
        self.actor.pulse(T + 1800)
        self.assertFalse(self.actor.state.plan)
        self.assertEqual(self.calls[-1]["actions"], ["WAIT"])
        self.assertEqual(self.calls[-1]["attribution"]["roles"], [])
        self.assertNotIn("proposal_id", self.calls[-1])
        self.worker.answer("WAIT")
        self.actor.pulse(T + 1900)
        self.tick(HOUR + 2000)
        self.assertNotIn("空仓等待记录", self.calls[-1]["messages"][-1]["content"])
        self.actor.close(T + HOUR + 2100)

    def test_cancellation_before_one_structural_question(self):
        self.open(stop_mark_px="48200")
        self.tick(1500, 48299)
        self.assertEqual(self.actor.state.plan.validity, "invalid")
        self.assertEqual(len(self.calls), 2)
        self.tick(1700, 48298)
        self.assertEqual(self.calls[-1]["management"]["reason"], "BOUNDARY")
        self.assertFalse(any(not o.reduce_only for o in self.actor.state.live()))
        self.worker.answer("WAIT", plan_state="invalid")
        self.actor.pulse(T + 1800)
        self.tick(1900, 48900)
        self.tick(2000, 48250)
        self.assertEqual(len(self.calls), 3)
        self.actor.close(T + 2100)
        self.assertTrue(self.db.verify())

    def test_planned_fills_and_near_target_do_not_consult_model(self):
        self.open()
        self.tick(1500, 49201)
        for row in stream(trade(1501, "through", "0.2", "49199")):
            self.actor.add(row)
        self.tick(1800, 50299)
        self.assertGreater(len(self.actor.state.fills), 1)
        self.assertEqual(len(self.calls), 2)
        stats = window(self.db, preview=True, start_ms=T)["stats"]
        self.assertEqual(stats["planning"]["program_events"]["PLANNED_FILL"], 1)
        self.actor.close(T + 1900)

    def test_expired_horizon_freezes_increases_without_removing_stop(self):
        self.open(horizon_min=1, repeat_if="独立回踩")
        for i in range(2000, 92001, 2000):
            self.tick(i)
        self.assertEqual(self.calls[-1]["management"]["reason"], "HORIZON")
        self.assertEqual(self.actor.state.plan.validity, "unknown")
        self.assertEqual(self.actor.state.plan.stop, 48300)
        self.assertFalse(any(not o.reduce_only for o in self.actor.state.live()))
        self.assertEqual(len(self.calls), 3)
        self.actor.close(T + 93000)
        self.assertTrue(self.db.verify())

    def test_authorized_horizon_exit_only_reports_after_fill(self):
        self.open(horizon_min=1, on_horizon="EXIT", repeat_if="独立回踩")
        for ms in range(2000, 64001, 2000):
            self.tick(ms)
        self.assertFalse(self.actor.state.account.qty)
        self.assertEqual([r["attribution"]["purpose"] for r in self.calls], ["PLAN", "HOLD", "CLOSE"])
        self.assertEqual(self.actor.plan_run.clock.carry["reason"], "HORIZON")
        self.actor.close(T + 64002)
        self.assertTrue(self.db.verify())

    def test_hourly_question_needs_new_close_and_is_consumed_once(self):
        self.open(basis_tf="1h", management_event=dict(ref="1h.high", operator=">=", choice="PROTECT_OR_HOLD"))
        clock = self.actor.plan_run.clock

        def observe(hour):
            state = replace(self.actor.state, now=T + hour * HOUR + 110)
            return clock.observe(state, state, [], {}, [], self.actor.market, {})

        self.assertIsNone(observe(1))
        self.assertEqual(clock.counts["EVENT_NOT_MET"], 1)
        with patch("fly.wake.plans._bar", return_value=dict(tf="1h", end=T + HOUR * 2, px="50301")):
            request = observe(2)
            self.assertEqual(request["management"], "HOURLY")
            clock.issued(request, {})
            self.assertIsNone(observe(3))
        self.actor.close(T + 1302)

    def test_new_calendar_notice_supersedes_concurrent_entry(self):
        event = dict(reason="CALENDAR_APPROACHING", event_id="e", version=1, topic="CPI",
                     at_ms=T + 10, available_ms=T + 10, scheduled_ms=T + 60000)
        with patch.object(self.actor, "_calendar_poll", side_effect=lambda now: [event] if now == T + 10 else []):
            self.answer(10, **pullback())
        self.assertFalse(self.actor.state.plan)
        self.assertEqual(self.actor.log["result"]["reason"], "STALE_REQUEST")
        self.assertEqual(len(self.calls), 2)
        self.actor.close(T + 12)

    def test_recover_held_without_second_entry(self):
        self.open()
        self.actor.close(T + 1400)
        self.start(1600)
        self.tick(1900, 49520)
        self.tick(3100, 49540)
        self.assertEqual(len(self.calls), 0)
        self.assertTrue(self.actor.state.account.qty)
        self.actor.close(T + 3200)

    def test_intrareply_invalidation_cannot_disappear(self):
        self.tick(4, 48299)
        self.tick(8)
        self.answer(10, **pullback())
        self.assertFalse(self.actor.state.plan)
        self.assertEqual(self.actor.log["result"]["reason"], "STOP_CROSSED")
        self.assertIn("最低到 48299", self.actor.log["result"]["notes"]["why"])
        self.actor.close(T + 11)

    def test_future_breakout_already_across_stop_records_both_prices(self):
        self.answer(10, **breakout(limit_px="49610", stop_mark_px="49501",
                                   trigger=dict(operator=">=", value="49600", ttl_ms=60000)))
        result = self.actor.log["result"]
        self.assertEqual(result["reason"], "STOP_CROSSED")
        self.assertIn("规划时标记价 49499", result["notes"]["why"])
        self.assertIn("多单止损价 49501", result["notes"]["why"])
        self.assertFalse(self.actor.state.orders)
        self.actor.close(T + 11)

    def test_gtc_auto_sells_into_better_bid_without_trigger_or_second_decision(self):
        self.tick(5, 49506)
        self.answer(10, **pullback(
            execution="GTC", limit_px="AUTO", direction="SHORT", rest_ttl_ms=60000,
            anchor="4h.high", invalidation=dict(ref="1h.high", confirm="CLOSE"),
            stop_mark_px="50700", adds=[], no_add_reason="单档",
            targets=[dict(execution="GTC", limit_px="48600", share_bps=10000)]))
        self.actor.pulse(T + 115)
        entry, = [o for o in self.actor.state.orders.values() if o.action == "OPEN"]
        self.assertEqual((entry.execution, entry.limit_px, entry.trigger), ("GTC", 49489, None))
        self.assertEqual(self.actor.state.fills[0]["px"], 49505)
        self.assertEqual(self.actor.state.plan.stop, 50700)
        self.assertEqual(len(self.calls), 1)
        self.actor.close(T + 120)
        self.assertTrue(self.db.verify())

    def test_new_quotes_are_rechecked_without_changing_approved_limit(self):
        self.tick(5, 49498)
        self.answer(10, **pullback())
        self.actor.pulse(T + 115)
        self.assertEqual(self.actor.state.fills[0]["px"], 49499)
        self.assertEqual(self.actor.state.plan.mandate["proposal"]["limit_px"], "49500")
        self.actor.close(T + 116)
        self.assertTrue(self.db.verify())

    def test_bad_supplement_spends_only_one_correction(self):
        proposal = pullback()
        proposal.pop("counter")
        self.answer(10, **proposal)
        self.assertEqual(len(self.calls), 2)
        self.answer(20, **proposal)
        self.assertEqual(self.actor.log["result"]["outcome"], "REJECTED")
        self.tick(MINUTE)
        self.assertFalse(self.actor.state.plan)
        self.assertEqual(len(self.calls), 2)
        self.actor.close(T + MINUTE + 10)

    def test_supplement_expires_with_first_cut(self):
        self.answer(100, **pullback(action="PREVIEW"))
        self.actor.pulse(T + 30_001)
        self.assertFalse(self.actor.pending)
        self.assertFalse(self.actor.state.plan)
        self.assertEqual(len(self.calls), 2)
        self.actor.close(T + 30_010)

    def test_one_new_bar_cannot_authorize_rolling_extensions(self):
        proposal = breakout(horizon_min=5)
        proposal.pop("trigger")
        self.open(**proposal)
        for i in range(3000, 300001, 3000):
            self.tick(i)
        self.actor.pulse(T + 300200)
        self.worker.answer("WAIT", plan_state="valid", continuation=dict(
            evidence="5m.close", invalidation="5m.low", minutes=1))
        self.actor.pulse(T + 300250)
        self.actor.pulse(T + 300251)
        self.assertEqual(self.actor.plan_run.clock.horizon, T + 360250)
        for i in range(303000, 363001, 3000):
            self.tick(i)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.actor.state.plan.validity, "unknown")
        self.assertEqual(self.actor.plan_run.clock.counts["NO_CONTINUATION_EVIDENCE"], 1)
        self.actor.close(T + 363010)
        self.assertTrue(self.db.verify())

    def test_budget_denial_does_not_loop_or_drop_exit_protection(self):
        self.answer(10, **pullback())
        self.actor.pulse(T + 1200)
        self.worker.answer(error="BUDGET_ERROR")
        self.actor.pulse(T + 1300)
        self.actor.pulse(T + 1301)
        self.assertEqual(self.actor.state.plan.stop, 48300)
        self.tick(1500, 48290)
        self.actor.pulse(T + 1900)
        self.tick(2000, 48280)
        self.assertFalse(self.actor.state.account.qty)
        self.assertEqual(self.calls[-1]["attribution"]["purpose"], "CLOSE")
        self.worker.answer(error="BUDGET_ERROR")
        self.actor.pulse(T + 2100)
        self.tick(3000)
        self.tick(20 * MINUTE)
        self.assertEqual(len(self.calls), 3)
        self.actor.close(T + 20 * MINUTE + 10)

    def test_pause_fences_late_reply_and_stop_start_requests_new_plan(self):
        self.actor.control("pause", T+5)
        self.worker.answer("WAIT")
        self.actor.pulse(T+10)
        self.tick(15)
        self.assertEqual(self.actor.state.mode, "PAUSED")
        self.assertEqual(len(self.calls), 1)
        self.actor.control("stop", T+20)
        self.actor.pulse(T+21)
        self.assertEqual(self.actor.state.mode, "STOPPED")
        self.actor.control("start", T+30)
        self.tick(35)
        self.assertEqual(self.actor.state.mode, "RUNNING")
        self.assertEqual(len(self.calls), 2)
        self.assertIn("proposal_id", self.calls[-1])
        self.actor.close(T+40)

    def test_same_direction_immediate_reentry_needs_new_evidence(self):
        self.open()
        self.tick(1500, 50299)
        self.tp(1600)
        self.tick(1800, 50301)
        self.answer(1900, **pullback())
        self.assertFalse(self.actor.state.plan)
        self.assertEqual(self.actor.log["result"]["reason"], "REENTRY_EVIDENCE_MISSING")
        self.actor.close(T + 1901)

    def test_approval_expiry_skips_renewal_but_explains_next_scan(self):
        self.answer(10, **breakout())
        self.tick(300, 49420)
        self.tick(25 * MINUTE)
        self.tick(HOUR)
        self.assertEqual(len(self.calls), 2)
        body = self.calls[-1]["messages"][-1]["content"]
        for text in ("上次授权零成交", '"trigger_step":1', '"triggered":false',
                     '"method":"BREAKOUT"', '"then":["49490"]', '"gap_streams"', "Book"):
            self.assertIn(text, body)
        self.assertFalse(self.actor.state.fills)
        self.actor.close(T + HOUR + 2)

    def test_optional_review_vote_stays_with_current_window(self):
        self.answer(10, action="WAIT", intent="NO_SETUP", why="无交易")
        q = dict(id="review-a", session=self.actor.recorder.session, end_ms=T+20,
                 expires_ms=T+HOUR+1000, rows=["12 0/0/0 0 0 0 0 0 0 2"], summary={})
        self.actor.recorder.review_gate = q
        self.tick(HOUR)
        self.assertIn("review_vote", self.calls[-1]["messages"][-1]["content"])
        self.answer(HOUR + 20, action="WAIT", intent="NO_SETUP", why="无新结构", review_vote="REVIEW")
        self.assertEqual(self.actor.review_vote, ("review-a","REVIEW"))
        self.actor.close(T+HOUR+30)
