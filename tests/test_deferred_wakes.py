"""A consumed book may delay a wake, but cannot change its cause."""

from unittest.mock import patch

from fly.runtime.session import LiveSession
from fly.strategies import payload
from tests.market.test_paper import T, book, mark, stream, trade
from tests.test_entry_attention import _EntrySession, legacy_price_reviews
from tests.test_runtime_session import Controlled


class DeferredWakeTests(_EntrySession):
    strategy = "aggressive"

    def defer(self, *, scheduled=False):
        self.feed(mark(0), book(0), trade(0, "seed", "0.01", "48000"))
        self.actor.pulse(T + 1)
        watch = [] if scheduled else [
            dict(metric="price", operator="<=", value="47500", direction="SHORT", check="depth")
        ]
        self.worker.answer("WAIT", next_min=15, watch=watch)
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        at = self.actor.scheduler.next_due_ms - T if scheduled else 30
        self.feed(mark(at, "47500"), book(at, "47500", "47502"),
                  trade(at, "at-bid", "0.01", "47500"))
        self.actor.pulse(T + at + 1)
        self.assertEqual(len(self.worker.requests), 1)
        if scheduled:
            self.assertEqual(self.actor.log["deferred_reason"], "MARKET_NOT_ALIGNED")
            self.assertFalse(self.actor.watch.conditions)
            self.assertIsNone(self.actor.scheduler.next_due_ms)
        else:
            self.assertNotIn("deferred", self.actor.log)
            self.assertTrue(self.actor.watch.conditions)
            self.assertGreater(self.actor.scheduler.next_due_ms, T + at)
        return at

    def quote(self, at):
        self.feed(mark(at, "48005"), book(at, "48004", "48006"))
        self.actor.pulse(T + at + 1)

    def finish(self, at):
        self.quote(at)
        self.assertEqual(len(self.worker.requests), 2)
        self.actor.close(T + at + 2)
        self.assertTrue(self.db.verify())

    @legacy_price_reviews
    def test_changed_book_does_not_reverse_an_unchanged_trade_crossing(self):
        at = self.defer()
        initial = self.actor.scheduler.to_dict()["conditions"][0][1]
        self.quote(at + 20)
        wake = self.actor.log["wake"]
        self.assertEqual(wake["reasons"], ["watch"])
        self.assertFalse(wake["urgent"])
        self.assertEqual(wake["at_ms"], T + at + 20)
        self.assertEqual(wake["observations"], [initial])
        self.assertEqual(wake["observations"][0]["recv_ms"], T + at)
        body = self.worker.requests[-1]["messages"][-1]["content"]
        self.assertEqual(body.count("当时47500"), 1)
        self.assertIn("48005", body)
        self.assertFalse(any("deferred" in v for _, v in self.db.decision_log()))
        self.finish(at + 40)

    def test_timer_keeps_its_due_time(self):
        at = self.defer(scheduled=True)
        self.quote(at + 20)
        wake = self.actor.log["wake"]
        self.assertEqual(wake["reasons"], ["SCHEDULED"])
        self.assertEqual(wake["observations"], [dict(reason="SCHEDULED", at_ms=T + at)])
        self.assertEqual(wake["at_ms"], T + at + 20)
        self.finish(at + 40)

    @legacy_price_reviews
    def test_delayed_price_review_also_starts_cooldown_at_reply(self):
        at = self.defer()
        self.quote(at + 20)
        self.worker.answer("WAIT", next_min=30, watch=[
            dict(metric="price", operator=">=", value="48100", direction="LONG", check="flow")
        ])
        self.actor.pulse(T + at + 30)
        self.actor.pulse(T + at + 31)
        self.feed(mark(at + 40, "48101"), book(at + 40, "48100", "48102"),
                  trade(at + 40, "rebound", "0.01", "48101"))
        self.actor.pulse(T + at + 41)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + at + 30 + 15 * 60000)
        self.finish(at + 50)

    @legacy_price_reviews
    def test_calendar_and_now_executable_touch_merge_once(self):
        at = self.defer()
        event = dict(reason="CALENDAR_APPROACHING", topic="CPI", at_ms=T + at + 20,
                     available_ms=T, scheduled_ms=T + 900000, event_id="CPI", version=1)
        with patch.object(self.actor, "_calendar_poll", return_value=[event]):
            self.quote(at + 20)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["CALENDAR_APPROACHING", "watch"])
        self.assertEqual(self.worker.requests[-1]["messages"][-1]["content"].count("当时47500"), 1)
        self.finish(at + 40)

    def test_pause_revokes_delayed_timer_and_resume_has_its_own_cause(self):
        at = self.defer(scheduled=True)
        self.actor.control("pause", T + at + 10)
        self.actor.pulse(T + at + 11)
        self.quote(at + 20)
        self.assertEqual(len(self.worker.requests), 1)
        self.actor.control("resume", T + at + 30)
        self.actor.pulse(T + at + 31)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["RECOVERY"])
        self.finish(at + 40)

    @legacy_price_reviews
    def test_restart_during_inference_does_not_count_the_same_touch_twice(self):
        at = self.defer()
        self.quote(at + 20)
        self.actor.close(T + at + 30)
        actor = LiveSession(self.db, Controlled(self.db), start_ms=T + at + 40,
                            payload=payload(self.strategy), resume=True)
        for row in stream(mark(at + 50), book(at + 50)):
            actor.add(row)
        actor.pulse(T + at + 51)
        self.assertEqual(actor.log["wake"]["reasons"], ["RECOVERY"])
        self.assertEqual([v["count"] for v in actor.unconfirmed.values()], [1])
        actor.close(T + at + 60)
        self.assertTrue(self.db.verify())
