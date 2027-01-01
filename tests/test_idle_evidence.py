"""A flat price reminder must have live evidence before it spends a call."""

from fly.decision.session import _restore_scheduler
from fly.market.model import FRAME_TIMEOUT
from fly.model import Event
from fly.runtime.session import LiveSession
from fly.runtime.strategy import _checkpoint
from fly.strategies import payload
from fly.wake import WakeScheduler
from tests.market.test_paper import T, book, gap, mark, trade
from tests.test_conditional_session import tick
from tests.test_entry_attention import _EntrySession, legacy_price_reviews
from tests.test_idle_wake import level
from tests.test_runtime_session import Controlled


@legacy_price_reviews
class EvidenceTests(_EntrySession):
    strategy = "aggressive"

    def arm(self, *watches):
        self.feed(*tick(0, 48000))
        self.actor.pulse(T + 1)
        self.worker.answer("WAIT", next_min=60, watch=list(watches))
        self.actor.pulse(T + 10)
        self.actor.pulse(T + 11)

    def cut(self, at, *rows):
        self.feed(*rows)
        self.actor.pulse(T + at + 1)

    def finish(self, at):
        self.assertFalse(self.actor.state.orders)
        self.actor.close(T + at + 2)
        self.assertTrue(self.db.verify())

    def test_queued_hit_rechecks_when_flow_warms_without_another_crossing_or_tick_writes(self):
        self.arm(level(check="flow"))
        self.cut(20, *tick(20, 48500))
        self.assertEqual(len(self.worker.requests), 1)
        saved = self.db.decision_checkpoint()
        self.assertEqual(saved["idle_pending"][0][1]["recv_ms"], T + 20)
        self.actor.scheduler = _restore_scheduler(saved)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 10 + 3600000)
        batch = self.db.last_batch
        for at in range(40, 100, 10):
            self.cut(at, *tick(at, 48501))
        self.assertEqual(self.db.last_batch, batch)
        for at in range(10000, 300000, 10000):
            self.cut(at, *tick(at, 48501))
        self.assertEqual(len(self.worker.requests), 1)
        self.cut(300000, *tick(300000, 48501))
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.log["wake"]["observations"][0]["recv_ms"], T + 20)
        self.assertIn("触价核对 15m主动成交未知 5m成交", self.worker.requests[-1]["messages"][-1]["content"])
        self.finish(300000)

    def test_rollback_can_ignore_waiting_evidence_but_new_reader_restores_and_validates_it(self):
        self.arm(level(check="flow"))
        self.cut(20, *tick(20, 48500))
        cp = self.db.decision_checkpoint()
        snapshot = self.actor.scheduler.to_dict()
        self.assertEqual(WakeScheduler.from_dict(snapshot).to_dict(), snapshot)
        row = cp["scheduler"]
        self.assertFalse(row["conditions"])
        self.assertEqual(WakeScheduler.from_dict(row).next_due_ms, T + 10 + 3600000)
        self.assertEqual(_restore_scheduler(cp).to_dict(), snapshot)
        for bad in (dict(idle_pending=[]), dict(idle_pending=cp["idle_pending"] * 2),
                    dict(scheduler=snapshot), dict(scheduler=dict(row, price_until=T + 100))):
            with self.assertRaises(ValueError):
                _restore_scheduler(cp | bad)
        event = Event("swap", 1, T + 21, "StrategyChanged", dict(
            previous=self.strategy, preset=payload("conservative")))
        switched, _ = _checkpoint(cp, event, self.db.last_batch + 1)
        self.assertNotIn("idle_pending", switched)
        self.assertIsNone(_restore_scheduler(switched).next_due_ms)
        self.finish(20)

    def test_oi_only_packet_can_release_pending_question_but_not_after_reversal(self):
        self.arm(level(check="oi"))
        self.cut(20, *tick(20, 48500))
        self.cut(30, *tick(30, 48499))
        self.cut(40, (40, "context", dict(oi="1000")))
        self.assertEqual(len(self.worker.requests), 1)
        self.assertFalse(self.actor.scheduler.to_dict()["conditions"])
        self.cut(50, *tick(50, 48500))
        self.assertEqual(self.actor.log["wake"]["observations"][0]["recv_ms"], T + 50)
        self.finish(50)

    def test_stale_oi_must_refresh_before_early_review(self):
        self.arm(level(metric="mark", check="oi"))
        self.cut(20, mark(20, oi="950"))
        self.cut(130000, *tick(130000, 48500))
        self.assertEqual(len(self.worker.requests), 1)
        self.cut(130100, (130100, "context", dict(oi="1100")))
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.log["wake"]["observations"][0]["recv_ms"], T + 130000)
        self.assertIn("OI 1100 BTC", self.worker.requests[-1]["messages"][-1]["content"])
        self.finish(130100)

    def test_unavailable_checks_do_not_tag_a_valid_sibling_or_mark_it_reviewed(self):
        self.arm(level(check="flow"), level(direction="SHORT", check="depth"))
        self.cut(20, *tick(20, 48500))
        self.assertEqual(len(self.worker.requests), 2)
        hit, = self.actor.log["wake"]["observations"]
        self.assertEqual(hit["check"], "depth")
        self.assertEqual(self.worker.requests[-1]["idle_wait"]["reviewed"], ["SHORT"])
        self.finish(20)

    def test_missing_flow_at_cooldown_end_does_not_spin_or_mask_original_timer(self):
        self.arm(level())
        self.cut(20, *tick(20, 48500))
        self.worker.answer("WAIT", next_min=60, watch=[
            level("48520", metric="mark", direction="SHORT", check="flow")
        ])
        self.actor.pulse(T + 30)
        self.actor.pulse(T + 31)
        self.cut(40, *tick(40, 48520))
        self.assertNotIn("idle_pending", self.db.decision_checkpoint())
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 30 + 900000)
        self.cut(900030, *tick(900030, 48520))
        self.assertTrue(self.db.decision_checkpoint()["idle_pending"])
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 30 + 3600000)
        self.cut(3600030, *tick(3600030, 48520))
        self.assertEqual(self.actor.log["wake"]["reasons"], ["SCHEDULED"])
        self.assertNotIn("reviewed", self.worker.requests[-1]["idle_wait"])
        self.assertFalse(self.actor.scheduler.to_dict()["conditions"])
        self.finish(3600030)

    def test_normal_trade_silence_cannot_complete_or_erase_a_price_path(self):
        self.arm(dict(level("47900", operator="<="), then=["48100"]))
        self.cut(20, *tick(20, 47900))
        self.cut(8000, mark(8000, "48200"), book(8000, "48199", "48201"))
        self.assertEqual(self.actor.watch.steps, {"w1": 1})
        self.assertEqual(len(self.worker.requests), 1)
        self.cut(17000, *tick(17000, 48101))
        self.assertEqual(self.actor.log["wake"]["observations"][0]["path"], ["47900", "48100"])
        self.finish(17000)

    def test_first_trade_after_socket_timeout_cannot_complete_old_path(self):
        self.arm(dict(level("47900", operator="<="), then=["48100"]))
        self.cut(20, *tick(20, 47900))
        at = 21 + FRAME_TIMEOUT * 1000
        self.cut(at, trade(at, "rally", "0.01", "48105"), mark(at), book(at))
        self.assertEqual(len(self.worker.requests), 1)
        self.assertFalse(self.actor.watch.steps)
        self.assertFalse(self.actor.scheduler.to_dict()["conditions"])
        self.finish(at)

    def test_data_gap_cannot_bridge_a_completed_but_blocked_path(self):
        self.arm(dict(level("47900", operator="<=", check="oi"), then=["48100"]))
        self.cut(20, *tick(20, 47900))
        self.cut(30, *tick(30, 48100))
        self.assertTrue(self.actor.scheduler.to_dict()["conditions"])
        self.cut(40, gap(40, "trade"))
        self.cut(60, gap(50, "trade", False), mark(60, oi="950"), trade(60, "print", "0.01", "48100"))
        self.assertEqual(len(self.worker.requests), 1)
        self.assertFalse(self.actor.scheduler.to_dict()["conditions"])
        self.finish(60)

    def test_live_handover_drops_blocked_hit_even_if_first_reconnect_frame_qualifies(self):
        self.arm(level(metric="mark", check="oi"))
        self.cut(20, *tick(20, 48500))
        self.assertTrue(self.actor.scheduler.to_dict()["conditions"])
        self.actor.close(T + 30)
        self.worker = Controlled(self.db)
        self.actor = LiveSession(self.db, self.worker, start_ms=T + 40,
                                 payload=payload(self.strategy), resume=True)
        self.cut(50, mark(50, "48501", oi="950"), book(50, "48500", "48502"))
        self.assertEqual(self.actor.log["wake"]["reasons"], ["RECOVERY"])
        self.assertEqual(len(self.worker.requests), 1)
        self.assertNotIn("reviewed", self.worker.requests[-1]["idle_wait"])
        self.finish(50)
