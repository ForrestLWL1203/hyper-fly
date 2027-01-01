"""Conditional entries through both the connected paper actor and archive replay."""

import json
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.decision.recorder import Recorder
from fly.decision.scenario import Scenario
from fly.decision.session import Session
from fly.market.journal import Archive
from fly.runtime.preferences import save_preferences
from fly.runtime.session import LiveSession
from fly.runtime.settings import SessionSettings
from fly.store import Store
from fly.strategies import payload
from fly.wake import WakePolicy
from tests.market.test_paper import T, book, gap, line, mark, stream, trade
from tests.market.test_wake import clock
from tests.test_decision_order_plan import PLAN, V9_PLAN
from tests.test_decision_protocol import reply
from tests.test_entry_attention import _EntrySession, legacy_price_reviews
from tests.test_runtime_session import Controlled


def proposal(**changes):
    return dict(
        limit_px="48065",
        plan=PLAN.copy(),
        trigger=dict(operator="<=", value="47950", then=["48060"], ttl_ms=60000),
    ) | changes


def tick(at, price):
    return (
        mark(at, str(price)),
        book(at, str(price - 1), str(price + 1)),
        trade(at, str(at), "0.01", str(price)),
    )


class ConditionalLiveTests(_EntrySession):
    strategy = "aggressive"

    def advance(self, at, *items):
        self.feed(*items)
        self.actor.pulse(T + at)

    def arm(self, **changes):
        self.advance(1, *tick(0, 48000))
        self.worker.answer("OPEN", **proposal(**changes))
        self.advance(10)
        self.advance(11)
        self.assertEqual(self.actor.log["result"]["outcome"], "APPROVED")
        (order,) = self.actor.state.live()
        self.assertTrue(order.awaiting_trigger)
        self.assertEqual(order.trigger_step, 0)
        return order.order_id

    def finish(self, at):
        self.actor.close(T + at)
        self.assertTrue(self.db.verify())

    def assert_flat(self):
        self.assertFalse(self.actor.state.account.qty)
        self.assertFalse(self.actor.state.fills)
        self.assertFalse(self.actor.state.live())

    def test_sequential_touch_authorizes_one_protected_ioc_without_another_call(self):
        oid = self.arm()
        # A late print predating the plan, a Binance trade and the wrong leg
        # cannot advance a path even if the mark and book have crossed it.
        self.advance(
            21,
            line(*trade(15, "late", "1", "47950"), exchange_ms=T + 5),
            line(*trade(16, "foreign", "1", "47950"), venue="binance"),
            mark(18, "47949"),
            book(18, "47948", "47950"),
            *tick(20, 48060),
        )
        self.assertEqual(self.actor.state.orders[oid].trigger_step, 0)
        self.advance(141, *tick(30, 47950), *tick(40, 48020))
        self.assertEqual(self.actor.state.orders[oid].trigger_step, 1)
        self.assertFalse(self.actor.state.fills)
        self.advance(241, *tick(150, 48060), *tick(160, 48061))
        self.assertFalse(self.actor.state.fills)
        self.assertEqual(len(self.worker.requests), 1)
        self.advance(251)
        self.assertEqual(self.actor.state.account.qty, Decimal("0.01"))
        self.assertEqual(self.actor.state.plan.stop, 47500)
        self.assertFalse(self.actor.state.live())
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["ENTRY_RESULT"])
        self.assertIn("标记止损47500", self.worker.requests[-1]["messages"][-1]["content"])
        self.worker.answer("WAIT", held=True)
        self.advance(260)
        self.advance(501, *tick(300, 47950), *tick(310, 48060))
        self.assertEqual(len(self.actor.state.fills), 1)
        self.assertEqual(len(self.actor.state.orders), 1)
        self.assertEqual(len(self.worker.requests), 2)
        self.finish(502)

    def test_short_cross_consuming_bid_waits_for_new_depth(self):
        self.arm(
            direction="SHORT", limit_px="48040", plan=dict(PLAN, stop_mark_px="48500"),
            trigger=dict(operator=">=", value="48100", then=["48050"], ttl_ms=60000),
        )
        self.advance(
            151, *tick(20, 48100), mark(40, "48050"), book(40, "48050", "48051"),
            trade(40, "at-bid", "0.01", "48050"),
        )
        self.assertFalse(self.actor.state.fills)
        self.advance(301, book(180, "48049", "48051"))
        self.assertEqual(self.actor.state.account.qty, Decimal("-0.01"))
        self.assertEqual(self.actor.state.plan.stop, 48500)
        self.finish(302)

    def test_zone_skips_overjump_then_enters_on_real_print_and_reports_partial_fill_once(self):
        oid = self.arm(trigger=dict(zone=["48040", "48060"], ttl_ms=60000), leverage=10)
        self.advance(41, *tick(20, 48080), *tick(30, 48010), mark(40, "48050"))
        self.assertTrue(self.actor.state.orders[oid].awaiting_trigger)
        self.assertEqual(len(self.worker.requests), 1)
        self.advance(151, *tick(50, 48060), book(70, "48059", "48061", sell_qty="0.004"))
        self.assertEqual(self.actor.state.account.qty, Decimal("0.004"))
        self.assertEqual(self.actor.state.plan.stop, 47500)
        self.assertEqual(self.actor.state.effective_leverage, 10)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["ENTRY_RESULT"])
        self.assertIn("余量已撤勿重复补单", self.worker.requests[-1]["messages"][-1]["content"])
        self.advance(300, *tick(200, 48040))
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(len(self.actor.state.fills), 1)
        self.finish(301)

    def test_zone_and_flow_need_one_qualifying_print_even_when_initial_price_is_inside(self):
        oid = self.arm(trigger=dict(zone=["47990", "48020"], min_flow_pct=55, ttl_ms=600000),
                       direction="SHORT", plan=dict(PLAN, stop_mark_px="48500"),
                       limit_px="47985", next_min=3)
        self.advance(21, *tick(20, 48000))
        for at in range(3000, 300001, 3000):
            self.advance(at + 1, *tick(at, 48030))
        self.assertTrue(self.actor.state.orders[oid].awaiting_trigger)
        self.assertEqual(len(self.worker.requests), 1)
        self.advance(300131, *tick(300010, 47990), book(300020, "47989", "47991"))
        self.assertEqual(self.actor.state.account.qty, Decimal("-0.01"))
        self.assertEqual(len(self.worker.requests), 2)
        self.assertTrue(self.worker.requests[-1]["held"])
        self.finish(300132)

    def test_authorization_expires_on_time_without_immediate_reapproval(self):
        oid = self.arm(trigger=dict(zone=["48040", "48060"], ttl_ms=181000), next_min=3)
        self.assertEqual(self.actor.log["result"]["notes"]["requested_minutes"], 3)
        for at in range(3000, 180001, 3000):
            self.advance(at + 1, *tick(at, 48000))
        self.advance(180011)
        self.assertEqual(len(self.worker.requests), 1)
        self.advance(181011, *tick(181010, 48040))
        self.assert_flat()
        self.assertEqual(self.actor.state.orders[oid].reason, "TRIGGER_EXPIRED")
        self.assertEqual(len(self.worker.requests), 1)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 900010)
        for at in range(183000, 900001, 3000):
            self.advance(at + 1, *tick(at, 48040))
        self.assert_flat()
        self.advance(900011)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["SCHEDULED"])
        self.finish(900012)

    def test_saved_limits_leave_authorized_trigger_and_stop_on_the_original_profile(self):
        root = Path(self.enterContext(TemporaryDirectory())) / "account"
        self.actor.settings = SessionSettings(self.actor, root, controlled=True)
        oid = self.arm()
        updated = dict(first_multiple="2", exposure_multiple="5", risk_fraction="0.02")
        save_preferences(root, 0, profiles={"aggressive": updated}, review=None)
        self.assertTrue(self.actor.settings.sync_for_entry())
        self.advance(151, *tick(20, 47950), *tick(40, 48060), book(50, "48059", "48061"))
        self.assertEqual(self.actor.state.orders[oid].config_version, 1)
        self.assertEqual(self.actor.state.account.qty, Decimal("0.01"))
        self.assertEqual(self.actor.state.plan.stop, 47500)
        self.assertIn("首仓≤1倍", self.worker.requests[-1]["messages"][-1]["content"])
        self.worker.answer("WAIT", held=True)
        self.advance(160)
        self.advance(161)
        self.advance(301, mark(200, "47400"), book(200, "47399", "47401"))
        self.advance(302)
        self.assertFalse(self.actor.state.account.qty)
        self.assertEqual(self.actor.state.rounds[-1]["reason"], "STOP")
        self.assertEqual(self.actor.state.config_version, 2)
        self.assertEqual(self.actor.state.config.first_multiple, 2)
        self.finish(310)

    def test_three_step_path_requires_the_last_rebound(self):
        oid = self.arm(trigger=dict(
            operator=">=", value="48040", then=["48010", "48060"], ttl_ms=60000,
        ))
        self.advance(151, *tick(20, 48040), *tick(30, 48060), *tick(40, 48010))
        self.assertEqual(self.actor.state.orders[oid].trigger_step, 2)
        self.assertFalse(self.actor.state.fills)
        self.assertEqual(len(self.worker.requests), 1)
        self.advance(301, *tick(190, 48060), book(200, "48059", "48061"))
        self.assertEqual(len(self.actor.state.fills), 1)
        self.assertEqual(self.actor.state.orders[oid].trigger_step, 3)
        self.finish(302)

    def test_gap_above_limit_never_chases_or_retries(self):
        self.arm()
        self.advance(201, *tick(20, 47950), *tick(40, 48060), book(50, "48099", "48101"))
        self.advance(421, *tick(220, 48060))
        self.assert_flat()
        self.finish(422)

    def test_old_but_unconsumed_quote_cannot_fill_and_late_refresh_cannot_revive(self):
        self.arm()
        self.advance(41, *tick(20, 47950), trade(40, "rise", "0.01", "48060"))
        self.advance(150)
        self.assertFalse(self.actor.state.fills)
        self.assertTrue(self.actor.state.live())
        self.advance(1641)
        self.assert_flat()
        self.advance(1901, book(1700, "48059", "48061"))
        self.assert_flat()
        self.finish(1902)

    def test_same_ms_depth_before_final_print_cannot_fill_the_new_ioc(self):
        self.arm()
        self.advance(141, *tick(20, 47950), *tick(40, 48060))
        self.assertFalse(self.actor.state.fills)
        self.assertTrue(self.actor.state.live())
        self.advance(161, book(160, "48061", "48063"))
        self.assertEqual(len(self.actor.state.fills), 1)
        self.assertEqual(self.actor.state.plan.first_fill_px, 48063)
        self.finish(162)

    def test_single_touch_outlives_the_five_second_reply_deadline(self):
        self.arm(trigger=dict(operator=">=", value="48060", ttl_ms=60000))
        self.advance(6001, *tick(3000, 48040), *tick(6000, 48060))
        self.assertFalse(self.actor.state.fills)
        self.assertEqual(len(self.worker.requests), 1)
        self.advance(6101, book(6020, "48059", "48061"))
        self.assertEqual(self.actor.state.account.qty, Decimal("0.01"))
        self.assertEqual(self.actor.state.plan.stop, 47500)
        self.finish(6102)

    def test_mark_invalidates_an_entry_even_after_dispatch_before_arrival(self):
        self.arm()
        self.advance(51, *tick(20, 47950), *tick(40, 48060))
        self.advance(201, mark(80, "47499"), *tick(90, 48060))
        self.assert_flat()
        self.finish(202)

    def test_partial_ioc_protects_only_actual_fill_and_never_tops_up(self):
        self.arm()
        self.advance(
            201, *tick(20, 47950), *tick(40, 48060),
            book(50, "48059", "48061", sell_qty="0.004"),
        )
        self.assertEqual(self.actor.state.plan.stop, 47500)
        self.assertEqual(self.actor.state.account.qty, Decimal("0.004"))
        self.assertFalse(self.actor.state.live())
        self.advance(401, *tick(210, 48060))
        self.assertEqual(len(self.actor.state.fills), 1)
        self.actor.suspend_model("MODEL_VERIFICATION_REQUIRED")
        self.advance(611, mark(500, "47499"), book(500, "47498", "47500"))
        self.assertFalse(self.actor.state.account.qty)
        self.assertEqual(self.actor.state.rounds[-1]["reason"], "STOP")
        self.assertEqual(len(self.actor.state.fills), 2)
        self.finish(612)

    def test_expiration_wins_at_exact_deadline(self):
        self.arm()
        self.advance(31, *tick(30, 47950))
        for at in range(3000, 60001, 3000):
            self.advance(at + 1, mark(at), book(at))
        self.assertTrue(self.actor.state.live())
        self.advance(60120, *tick(60010, 48060))
        self.assert_flat()
        self.finish(60121)

    def test_book_disconnect_discards_partial_path(self):
        self.arm()
        self.advance(51, *tick(20, 47950), gap(30, "book"), gap(40, "book", False))
        self.advance(201, *tick(60, 48060))
        self.assert_flat()
        self.finish(202)

    def test_restart_does_not_inherit_old_permission(self):
        self.arm()
        self.advance(31, *tick(30, 47950))
        self.worker = Controlled(self.db)
        self.actor = LiveSession(
            self.db, self.worker, start_ms=T + 40, payload=payload(self.strategy), resume=True,
        )
        self.advance(201, *tick(60, 48060))
        self.assert_flat()
        self.finish(202)

    def test_restart_beyond_ioc_arrival_cannot_backfill_from_pre_crash_depth(self):
        self.arm()
        self.advance(61, *tick(30, 47950), *tick(40, 48060), book(60, "48059", "48061"))
        self.worker = Controlled(self.db)
        self.actor = LiveSession(
            self.db, self.worker, start_ms=T + 200, payload=payload(self.strategy), resume=True,
        )
        self.advance(401, *tick(210, 48060))
        self.assert_flat()
        self.finish(402)

    def test_revoked_model_cannot_fill_an_already_triggered_entry(self):
        self.arm()
        self.advance(61, *tick(30, 47950), *tick(40, 48060), book(60, "48059", "48061"))
        self.actor.suspend_model("MODEL_VERIFICATION_REQUIRED")
        self.advance(201)
        self.assert_flat()
        self.assertEqual(len(self.worker.requests), 1)
        self.finish(202)

    def test_pause_before_hit(self):
        self.arm()
        self.advance(31, *tick(30, 47950))
        self.actor.control("pause", T + 40)
        self.advance(201, *tick(50, 48060))
        self.assert_flat()
        self.finish(202)

    def change_model(self, at):
        replacement = Controlled(self.db)
        self.actor.handover(
            replacement, model="qwen", binding=dict(model_name="next"), revision=1,
            timeout_ms=10000, now=T + at,
        )
        self.advance(at + 1)
        self.assertTrue(self.worker.closed)
        self.assertEqual(len(replacement.requests), 1)
        self.assertIn("HANDOVER", self.actor.log["wake"]["reasons"])

    def test_handover_cancels_old_model_after_partial_path(self):
        self.arm()
        self.advance(31, *tick(30, 47950))
        self.change_model(40)
        self.assert_flat()
        self.advance(201, *tick(50, 48060), book(60, "48059", "48061"))
        self.assert_flat()
        self.finish(202)

    def test_handover_at_arrival_wins_even_if_the_path_has_finished(self):
        self.arm()
        self.advance(61, *tick(30, 47950), *tick(40, 48060), book(60, "48059", "48061"))
        self.change_model(140)
        self.assert_flat()
        self.finish(142)

    def test_operator_can_revoke_an_armed_entry(self):
        oid = self.arm()
        state = self.actor.state
        request = dict(action="MANUAL_CANCEL", account_version=state.version,
                       plan_id=state.plan.plan_id, order_id=oid)
        self.actor.control("cancel", T + 20, request=request)
        self.advance(201, *tick(60, 47950), *tick(70, 48060))
        self.assert_flat()
        self.finish(202)

    def touch_at_scheduled_review(self):
        # The identical print arrives exactly 15 minutes after either reply.
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 900010)
        for at in range(3000, 900001, 3000):
            self.advance(at + 1, *tick(at, 48000))
        self.assertEqual(len(self.worker.requests), 1)
        self.advance(900210, *tick(900010, 48060))
        self.assertFalse(self.actor.state.fills)

    def test_review_due_at_last_touch_waits_for_the_entry_receipt(self):
        self.arm(trigger=dict(operator=">=", value="48060", ttl_ms=1200000), next_min=15)
        self.touch_at_scheduled_review()
        self.assertEqual(len(self.worker.requests), 1)
        self.advance(900251, book(900250, "48059", "48061"))
        fill, = self.actor.state.fills
        self.assertEqual(fill["time_ms"], T + 900250)
        self.assertEqual(self.actor.state.account.qty, Decimal("0.01"))
        self.assertEqual(self.actor.state.plan.stop, 47500)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertTrue(self.worker.requests[-1]["held"])
        self.assertIn("标记止损47500", self.worker.requests[-1]["messages"][-1]["content"])
        self.assertEqual(self.actor.log["wake"]["reasons"], ["ENTRY_RESULT"])
        self.finish(900252)

    @legacy_price_reviews
    def test_watch_at_same_touch_only_reviews_previous_decision_once(self):
        self.advance(1, *tick(0, 48000))
        why, review = "突破仍缺成交证据", "触及48060复核主动买入"
        watch = dict(direction="LONG", metric="price", operator=">=", value="48060", check="flow")
        self.worker.answer("WAIT", next_min=15, why=why, review=review, watch=[watch])
        self.advance(10)
        self.advance(11)
        self.touch_at_scheduled_review()
        self.assertCountEqual(self.actor.log["wake"]["reasons"], ["watch", "SCHEDULED"])
        self.advance(900251, book(900250, "48059", "48061"))
        self.assertEqual(len(self.worker.requests), 2)
        request = self.worker.requests[-1]
        self.assertFalse(request["held"])
        lines = request["messages"][-1]["content"].splitlines()
        prior = json.loads(next(s.removeprefix("上次已处理 ") for s in lines if s.startswith("上次已处理 ")))
        self.assertEqual((prior["action"], prior["why"], prior["review"]), ("WAIT", why, review))
        self.assert_flat()
        self.assertFalse(self.actor.state.orders)
        self.finish(900252)

    @legacy_price_reviews
    def test_model_can_cancel_armed_order_from_the_next_snapshot(self):
        oid = self.arm(
            plan=V9_PLAN,
            trigger=dict(operator="<=", value="47950", then=["48060"], ttl_ms=300000),
            next_min=3,
        )
        self.advance(31, *tick(30, 47950))
        for at in range(3000, 180001, 3000):
            self.advance(at + 1, *tick(at, 48000))
        self.assertEqual(len(self.worker.requests), 1)
        self.advance(180011)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertIn("48060", self.worker.requests[-1]["messages"][-1]["content"])
        self.worker.answer("CANCEL", order_id="o1")
        self.advance(180020)
        self.advance(180201, *tick(180050, 48060))
        self.assert_flat()
        self.assertEqual(self.actor.state.orders[oid].reason, "USER")
        self.finish(180202)


class ConditionalArchiveTests(TestCase):
    def test_checkpoint_retains_the_same_partial_path_during_offline_replay(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        script, market, db = root / "script.jsonl", root / "archive.sqlite", root / "paper.sqlite"
        commands = (
            dict(kind="Init", payload=payload("aggressive")),
            dict(kind="Session"),
            dict(kind="Answer", delay_ms=10, reply=reply(0, "OPEN", **proposal())["reply"]),
        )
        script.write_text("".join(json.dumps(row) + "\n" for row in commands))
        rows = list(stream(
            *tick(0, 48000), *tick(30, 47950), *tick(50, 48060), book(70, "48059", "48061"),
            clock(151),
        ))
        with Archive(market, create=True) as archive:
            for row in rows:
                archive.add(row)
        for through in (6, len(rows)):
            with Archive(market) as archive, Store(db) as store:
                recorder = Recorder(None)
                scenario = Scenario.read(script, T, recorder.texts)
                actor = Session(store, archive, scenario, recorder, WakePolicy(), "offline")
                actor.run(through)
                if through == 6:
                    (order,) = store.state.live()
                    self.assertEqual(order.trigger_step, 1)
                    self.assertFalse(store.state.fills)
                else:
                    self.assertEqual(store.state.account.qty, Decimal("0.01"))
                    self.assertEqual(store.state.plan.stop, 47500)
                    self.assertEqual(len(store.state.fills), 1)
                self.assertTrue(store.verify())
