"""Managed idle reservations, price edges and interrupts on a synthetic paper actor."""

from unittest.mock import patch

from fly.decision.calendar_alerts import CalendarAlerts, MINUTE
from fly.decision.context import Texts
from fly.market.model import digest
from fly.market.reviews import Watch
from fly.runtime import continuation
from fly.runtime.session import LiveSession
from fly.strategies import payload
from fly.wake import WakeScheduler
from tests.market.test_paper import T, book, mark, stream, trade
from tests.test_calendar_alerts import event
from tests.test_decision_order_plan import V9_PLAN as PLAN
from tests.test_entry_attention import _EntrySession, legacy_price_reviews
from tests.test_runtime_session import Controlled


def level(value="48500", metric="price", operator=">=", *, direction="LONG", check="depth"):
    return dict(metric=metric, operator=operator, value=value, direction=direction, check=check)


@legacy_price_reviews
class IdleWakeTests(_EntrySession):
    strategy = "aggressive"

    def start(self):
        self.feed(mark(0), book(0), trade(0, "start", "0.01", "48000"))
        self.actor.pulse(T + 1)

    def wait(self, at, *watch, minutes=60):
        self.worker.answer("WAIT", next_min=minutes, watch=list(watch))
        self.actor.pulse(T + at)
        self.actor.pulse(T + at + 1)

    def tick(self, at, price=48500):
        self.feed(mark(at, str(price)), book(at, str(price - 1), str(price + 1)),
                  trade(at, str(at), "0.01", str(price)))
        self.actor.pulse(T + at + 1)

    def finish(self, at):
        self.assertFalse(self.actor.state.orders)
        self.actor.close(T + at)
        self.assertTrue(self.db.verify())

    def test_first_touch_interrupts_long_timer_and_merges_edges_once(self):
        self.start()
        self.wait(10, level(), level(metric="mid"), level(metric="mark"))
        cp = self.db.decision_checkpoint()
        restored = WakeScheduler.from_dict(cp["scheduler"])
        self.assertTrue(restored.idle_wait)
        self.assertEqual(restored.next_due_ms, T + 10 + 60 * MINUTE)
        self.assertEqual(len(Watch.from_dict(cp["watch"]).conditions), 3)
        self.tick(30, 48499)
        self.assertEqual(len(self.worker.requests), 1)
        self.tick(50)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["watch"])
        self.assertIn("48500", self.worker.requests[-1]["messages"][-1]["content"])
        self.assertFalse(self.actor.watch.conditions)
        self.assertIsNone(self.actor.scheduler.next_due_ms)
        self.wait(65, level("48500.0", direction="SHORT"))
        self.tick(80)
        self.tick(90, 48499)
        self.tick(100)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 65 + 15 * MINUTE)
        cp = self.db.decision_checkpoint()
        self.assertEqual(WakeScheduler.from_dict(cp["scheduler"]).to_dict(), cp["scheduler"])
        self.finish(102)

    def test_new_downside_price_and_metric_share_the_cooldown_from_wait_reply(self):
        self.start()
        self.wait(10, level())
        self.tick(30)
        self.wait(1050, level("48490", "mark", "<=", direction="SHORT"))
        self.tick(1070, 48480)
        due = 1050 + 15 * MINUTE
        self.assertEqual(self.actor.scheduler.next_due_ms, T + due)
        self.tick(due - 2, 48475)
        self.assertEqual(len(self.worker.requests), 2)
        self.actor.pulse(T + due + 1)
        self.assertEqual(len(self.worker.requests), 3)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["watch"])
        self.assertEqual(self.actor.log["wake"]["observations"][0]["recv_ms"], T + 1070)
        self.assertIsNone(self.actor.scheduler.next_due_ms)
        self.finish(due + 2)

    def test_reversed_touch_drops_at_cooldown_end_and_next_crossing_wakes(self):
        self.start()
        self.wait(10, level())
        self.tick(30)
        self.wait(50, level("48520", direction="SHORT"))
        self.tick(70, 48521)
        due = 50 + 15 * MINUTE
        self.tick(due - 2, 48510)
        self.actor.pulse(T + due + 1)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 50 + 60 * MINUTE)
        self.tick(due + 10, 48520)
        self.assertEqual(len(self.worker.requests), 3)
        self.assertEqual(self.actor.log["wake"]["observations"][0]["recv_ms"], T + due + 10)
        self.finish(due + 12)

    def test_stale_trade_cannot_wake_and_original_reservation_still_fires(self):
        self.start()
        self.wait(10, level())
        self.tick(30)
        self.wait(50, level("48520", direction="SHORT"), minutes=30)
        self.tick(70, 48521)
        due = 50 + 15 * MINUTE
        self.feed(mark(due, "48521"), book(due, "48520", "48522"))
        self.actor.pulse(T + due + 1)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 50 + 30 * MINUTE)
        self.tick(50 + 30 * MINUTE, 48500)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["SCHEDULED"])
        self.finish(52 + 30 * MINUTE)

    def test_timer_and_valid_cooled_touch_merge_once(self):
        self.start()
        self.wait(10, level())
        self.tick(30)
        self.wait(50, level("48520", direction="SHORT"), minutes=15)
        self.tick(70, 48521)
        due = 50 + 15 * MINUTE
        for at in range(10000, due, 10000):
            self.feed(mark(at, "48521"))
        self.tick(due, 48522)
        self.assertEqual(len(self.worker.requests), 3)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["watch", "SCHEDULED"])
        self.finish(due + 2)

    def test_only_the_still_valid_side_survives_multiple_crossings(self):
        self.start()
        self.wait(10, level())
        self.tick(30)
        self.wait(50, level("48520", metric="mark", direction="SHORT"),
                  level("48480", "price", "<=", direction="SHORT", check="depth"))
        self.assertEqual(len(self.actor.watch.conditions), 2)
        self.tick(70, 48521)
        self.tick(90, 48479)
        due = 50 + 15 * MINUTE
        for at in range(10000, due - 2, 10000):
            self.feed(mark(at, "48479"))
        self.tick(due - 2, 48475)
        self.assertEqual(len(self.worker.requests), 2)
        self.actor.pulse(T + due + 1)
        self.assertEqual(len(self.worker.requests), 3)
        hit, = self.actor.log["wake"]["observations"]
        self.assertEqual((hit["threshold"], hit["recv_ms"]), ("48480", T + 90))
        self.assertEqual((hit["direction"], hit["check"]), ("SHORT", "depth"))
        self.finish(due + 2)

    def test_calendar_overrides_cooldown_but_does_not_restart_or_bypass_it(self):
        self.calendar_in_20_minutes()
        self.start()
        self.wait(10, level())
        self.tick(30)
        self.wait(50, level("48520", direction="SHORT"))
        self.tick(70, 48521)
        at = 5 * MINUTE
        self.tick(at, 48521)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["CALENDAR_APPROACHING"])
        self.wait(at + 20, level("48530", "mid", direction="SHORT"))
        self.tick(at + 40, 48531)
        self.assertEqual(len(self.worker.requests), 3)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 50 + 15 * MINUTE)
        self.finish(at + 42)

    def test_old_level_checkpoint_migrates_and_pending_review_survives_round_trip(self):
        self.start()
        self.wait(10, level())
        self.tick(30)
        saved = self.db.decision_checkpoint()["scheduler"]
        self.assertTrue(saved["price_review"])
        self.actor.scheduler = WakeScheduler.from_dict(saved)
        self.wait(50, level("48520", direction="SHORT"))
        self.tick(70, 48521)
        saved = self.db.decision_checkpoint()["scheduler"]
        saved.pop("price_until")
        saved["recent_levels"] = [["hl", "price", ">=", "48500", T + 30]]
        restored = WakeScheduler.from_dict(saved)
        self.assertEqual(restored.next_due_ms, T + 50 + 15 * MINUTE)
        self.assertNotIn("recent_levels", restored.to_dict())
        self.finish(72)

    def test_legacy_spread_and_reference_hits_do_not_interrupt_idle_wait(self):
        self.start()
        self.wait(10, level())
        saved = self.db.decision_checkpoint()["scheduler"]
        hits = [
            dict(reason="watch", venue="hl", metric="spread_bps", watch_id="spread"),
            dict(reason="watch", venue="binance", metric="price", watch_id="reference"),
        ]
        saved["conditions"] = [["decision", hit] for hit in hits]
        restored = WakeScheduler.from_dict(saved)
        self.assertFalse(restored.to_dict()["conditions"])
        self.assertIsNone(restored.observe(self.actor.state, [], conditions=hits))
        self.assertEqual(restored.next_due_ms, T + 10 + 60 * MINUTE)
        self.finish(12)

    def test_crossing_while_thinking_rechecked_without_submitting_an_order(self):
        self.start()
        self.tick(30, 48501)
        self.wait(50, level())
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["watch"])
        self.finish(52)

    def test_touch_that_consumes_the_quote_is_dropped_if_trade_reverses(self):
        self.start()
        self.wait(10, level("47999", "price", "<="))
        self.feed(trade(30, "at-bid", "0.01", "47999"))
        self.actor.pulse(T + 31)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertTrue(self.actor.watch.conditions)
        self.tick(50, 48005)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertFalse(self.actor.scheduler.to_dict()["conditions"])
        self.tick(70, 47998)
        self.assertEqual(len(self.worker.requests), 2)
        body = self.worker.requests[-1]["messages"][-1]["content"]
        self.assertIn("当时47998", body)
        self.finish(72)

    def test_condition_true_at_snapshot_must_reset_then_cross(self):
        self.start()
        self.wait(10, level("48000"), minutes=5)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 10 + 15 * MINUTE)
        self.tick(30, 48001)
        self.assertEqual(len(self.worker.requests), 1)
        self.tick(50, 47999)
        self.tick(70, 48000)
        self.assertEqual(len(self.worker.requests), 2)
        self.finish(72)

    def test_open_cannot_borrow_the_long_wait_window(self):
        self.start()
        self.worker.answer("OPEN", next_min=60, plan=PLAN)
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        self.assertEqual(self.actor.log["result"]["outcome"], "REJECTED")
        self.assertFalse(self.actor.scheduler.idle_wait)
        self.finish(12)

    def test_unfilled_order_cannot_borrow_the_long_wait_window(self):
        self.submit(execution="ALO", limit_px="48000", rest_ttl_ms=1800000)
        self.assertTrue(self.actor.state.live())
        self.assertFalse(self.actor.scheduler.idle_wait)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 10 + 15 * MINUTE)
        self.actor.close(T + 120)
        self.assertTrue(self.db.verify())

    def test_no_trigger_uses_long_timer(self):
        self.start()
        self.wait(10, level(check="flow"))
        due = 10 + 60 * MINUTE
        self.tick(due - 2, 48300)
        self.assertEqual(len(self.worker.requests), 1)
        self.actor.pulse(T + due + 1)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertIn("SCHEDULED", self.actor.log["wake"]["reasons"])
        message = self.worker.requests[-1]["messages"][-1]["content"]
        self.assertIn("对照上轮review判断变化", message)
        self.assertIn("当时登记1条提醒 LONG price≥$48500 flow", message)
        self.assertNotIn("价格路径已完成", message)
        self.finish(due + 2)

    def calendar_in_20_minutes(self):
        row = event(when=T + 20 * MINUTE, known_ms=T - 1)
        self.enterContext(patch("fly.decision.calendar_alerts._read", return_value=dict(
            events=[row], checked_ms=T, coverage_missing=False, revision=1, next_change_ms=None
        )))
        self.actor.calendar = CalendarAlerts("calendar", start_ms=T)

    def test_calendar_crossing_breaks_idle_wait(self):
        self.calendar_in_20_minutes()
        self.start()
        self.wait(10, level())
        self.tick(5 * MINUTE, 48000)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertIn("CALENDAR_APPROACHING", self.actor.log["wake"]["reasons"])
        self.finish(5 * MINUTE + 2)


class SeedUpgradeTests(_EntrySession):
    strategy = "conservative"

    def test_only_unreviewed_known_predecessors_receive_the_new_horizon_guidance(self):
        for strategy, versions in continuation._INTRADAY_SEEDS.items():
            candidate = Texts.read(trader=strategy)
            self.assertEqual(digest(candidate.style), versions[-1])
            old = Texts.read(trader=strategy, saved_style="之前的模板")
            for version in versions[:-1]:
                with patch.object(continuation, "digest", side_effect=[version, versions[-1]]):
                    self.assertEqual(continuation.upgrade_seed(old, strategy, {}), candidate)
            self.assertIs(continuation.upgrade_seed(old, strategy, {}), old)
            self.assertIs(continuation.upgrade_seed(candidate, strategy, {}), candidate)

    def test_resume_records_only_the_known_unreviewed_seed_upgrade(self):
        self.submit()
        self.worker.answer("WAIT", held=True, next_min=5)
        self.actor.pulse(T + 120)
        self.actor.close(T + 130)
        qty = self.actor.state.account.qty
        stop = self.actor.state.plan.stop
        self.assertTrue(qty and stop)
        old = self.actor.recorder.texts
        new = Texts.read(trader=self.strategy, saved_style="已更新的模拟模板。")
        self.assertEqual(digest(old.style), continuation._INTRADAY_SEEDS[self.strategy][-1])
        replacement = {self.strategy: (digest(old.style), digest(new.style))}
        original = Texts.read

        def read(*args, **kwargs):
            if kwargs.get("trader") == self.strategy and kwargs.get("saved_style") is None:
                return new
            return original(*args, **kwargs)

        with patch.dict(continuation._INTRADAY_SEEDS, replacement), patch.object(Texts, "read", side_effect=read):
            for review in (dict(rollback="saved"), dict(end_ms=T)):
                self.assertIs(continuation.upgrade_seed(old, self.strategy, review), old)
            actor = LiveSession(self.db, Controlled(self.db), start_ms=T + 200,
                                payload=payload(self.strategy), resume=True)
            self.assertEqual(actor.recorder.texts, new)
            self.assertEqual(self.db.decision_checkpoint()["style"], new.style)
            for row in stream(mark(220), book(220)):
                actor.add(row)
            actor.pulse(T + 221)
            self.assertEqual(actor.state.account.qty, qty)
            self.assertEqual(actor.state.plan.stop, stop)
            request, = actor.worker.requests
            self.assertIn(new.style, request["messages"][1]["content"])
            self.assertTrue(request["held"])
            self.assertNotIn("idle_wait", request)
            actor.close(T + 230)
        self.assertTrue(self.db.verify())
