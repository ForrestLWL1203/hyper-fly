"""Paper-only regressions covering the timer, the actual model input and the audit cut."""

from fly.decision.entry_memory import cadence, reservation
from fly.decision.recorder import Recorder
from tests.market.test_paper import T, book, mark, trade
from tests.test_conditional_session import tick
from tests.test_entry_attention import _EntrySession, legacy_price_reviews
from tests.test_idle_wake import level


class IdleCadenceTests(_EntrySession):
    strategy = "aggressive"

    def test_bad_response_cannot_start_a_five_minute_idle_loop(self):
        self.feed(*tick(0, 48000))
        self.actor.pulse(T + 1)
        self.worker.answer(error="REPLY_WATCH")
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        self.assertEqual(self.actor.alarm, (T + 900010, "RECOVERY"))
        self.feed(*tick(300010, 48001))
        self.actor.pulse(T + 300011)
        self.assertEqual(len(self.worker.requests), 1)
        self.feed(*tick(900009, 48001))
        self.actor.pulse(T + 900011)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertFalse(self.actor.state.orders)
        self.actor.close(T + 900012)
        self.assertTrue(self.db.verify())

    def test_same_timer_wait_backs_off_and_displacement_resets(self):
        at = 0
        for i, (price, delay) in enumerate([(48000, 30), (48000, 45), (48000, 60), (48700, 30)]):
            self.feed(*tick(at, price))
            self.actor.pulse(T + at + 1)
            self.assertEqual(len(self.worker.requests), i + 1)
            if i:
                self.assertEqual(self.actor.log["wake"]["reasons"], ["SCHEDULED"])
            self.worker.answer("WAIT", next_min=15)
            self.actor.pulse(T + at + 10)
            self.actor.pulse(T + at + 11)
            result = self.actor.log["result"]
            self.assertEqual(result["notes"]["requested_minutes"], 15)
            self.assertEqual(result["next_min"], delay)
            cp = self.db.decision_checkpoint()
            self.assertEqual(bool(cp.get("idle_extended")), delay > 30)
            self.assertNotIn("requested_minutes", cp["recorder"]["prior"])
            if i == 1:
                data = self.actor.recorder.to_dict()
                other = Recorder(None, session=data["session"])
                other.restore(data)
                self.assertEqual(other.to_dict(), data)
            at += 10 + delay * 60_000
            self.assertEqual(self.actor.scheduler.next_due_ms, T + at)
            self.actor.pulse(T + at - 1)
            self.assertEqual(len(self.worker.requests), i + 1)
        self.actor.close(T + at)
        self.assertTrue(self.db.verify())

    def test_cadence_uses_only_latest_complete_atr_and_matching_fresh_metric(self):
        now = T // 900000 * 900000
        bar = dict(coverage="complete", open_ms=now - 900000)
        hl = dict(candles={"windows": {"15m": dict(atr14="100", closed=bar)}},
                  book=dict(bid="47999", ask="48001", mid="48000"),
                  health=dict(book=dict(age_ms=0, status="ok")))
        market = dict(venues=dict(hl=hl), as_of_ms=now)
        req = dict(reasons=["SCHEDULED"])
        prior = dict(values=dict(bid="47950", ask="47952"))
        policy = dict(default_minutes=30, **cadence(market, req, None, False))
        near = [level("48100", metric="mid")]
        self.assertEqual(reservation(policy, near, 15), 15)
        self.assertEqual(reservation(policy, [level("48101", metric="mid")], 15), 30)
        self.assertEqual(reservation(policy, [level("48010", metric="mark")], 15), 30)
        self.assertEqual(reservation(policy, [], 60), 60)
        self.assertEqual(reservation({}, [], 15), 15)
        repeat = cadence(market, req, prior, False)
        self.assertEqual(reservation(repeat, near, 15), 45)
        self.assertEqual(reservation(repeat, near, 55), 55)
        self.assertNotIn("repeat_floor", cadence(market, dict(reasons=["CONDITION", "SCHEDULED"]), prior, True))
        for delta in (0, -1800000):
            bar["open_ms"] = now + delta
            self.assertEqual(cadence(market, req, prior, True), {"cadence": 1})
        self.actor.close(T + 1)

    @legacy_price_reviews
    def test_quiet_tape_produces_both_windows_in_the_actual_price_review(self):
        self.feed(*tick(0, 48000))
        self.actor.pulse(T + 1)
        self.worker.answer("WAIT", next_min=60, watch=[level(check="flow", metric="mid")])
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)
        # One connection, 10s quotes and 20s prints. The final quote crosses
        # mid while the last print has expired as an executable price.
        for at in range(10000, 910001, 10000):
            mid = 48501 if at == 910000 else 48000
            self.feed(mark(at, str(mid)), book(at, str(mid - 1), str(mid + 1)))
            if at % 20000 == 0:
                self.feed(trade(at, str(at), "0.01", "48000"))
            self.actor.pulse(T + at + 1)
            self.assertEqual(len(self.worker.requests), 2 if at == 910000 else 1)
        last = self.worker.requests[-1]["messages"][-1]["content"]
        self.assertIn("触价核对 15m成交", last)
        self.assertIn("5m成交", last)
        review, = (line for line in last.splitlines() if "触价核对 15m成交" in line)
        self.assertNotIn("主动成交未知", review)
        self.assertIn("上轮空仓快照", last)
        self.assertIsNone(self.actor.market.venues["hl"].metric("price", T + 910001))
        self.assertTrue(self.actor.log["trade_flow"]["ready_5m"])
        self.assertTrue(self.actor.log["trade_flow"]["ready_15m"])
        self.assertEqual(self.actor.log["trade_flow"]["since_ms"], T)
        self.actor.close(T + 910002)
        self.assertTrue(self.db.verify())
