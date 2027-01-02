"""Real planning loop with scripted HL closes and an isolated controlled worker."""
from unittest.mock import patch

from fly.market.candles import MINUTE, HOUR
from fly.market.model import digest
from fly.wake.flat import regular
from fly.wake.plans import PlanClock
from tests.market.test_paper import T
from tests.test_mandate import short
from tests.test_plan_schedule import _PlanSession
from tests.test_planning import breakout, decline, pullback


NONE = dict(action="WAIT", intent="NO_SETUP", why="多空均无候选")


class FlatTests(_PlanSession):
    @property
    def clock(self):
        return self.actor.plan_run.clock

    def bars(self, rows):
        original = self.actor.market.snapshot

        def snapshot(now):
            data = original(now)
            bar = data["venues"]["hl"]["candles"]["windows"]["15m"]["closed"]
            index = (now - T) // (15 * MINUTE)
            if index in rows:
                close, volume, coverage = rows[index]
                bar.update(high=str(max(49600, close)), low=str(min(49200, close)),
                           close=str(close), volume=str(volume), coverage=coverage)
                data["snapshot_id"] = digest({k: v for k, v in data.items() if k != "snapshot_id"})
            return data
        self.enterContext(patch.object(self.actor.market, "snapshot", snapshot))

    def finish(self, ms):
        self.actor.close(T + ms)
        self.assertTrue(self.db.verify())

    def test_evidence_does_not_move_the_grid(self):
        self.answer(10, **decline(blocker="EVIDENCE", await_close="15m"))
        self.tick(15 * MINUTE)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.clock.scan, T + 30 * MINUTE)
        self.answer(15 * MINUTE + 10, **decline(blocker="EVIDENCE", await_close="5m"))
        self.tick(20 * MINUTE)
        self.assertEqual(len(self.calls), 2)
        self.tick(30 * MINUTE)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.clock.scan, T + HOUR)
        self.finish(30 * MINUTE + 3)

    def test_only_consecutive_stable_no_setup_slows_down_and_survives_restart(self):
        self.answer(10, **decline())
        self.tick(30 * MINUTE)
        self.answer(30 * MINUTE + 10, **NONE)
        self.assertEqual(self.clock.cadence.quiet, 1)
        self.tick(HOUR)
        self.answer(HOUR + 10, **NONE)
        self.assertEqual(self.clock.cadence.quiet, 2)
        self.assertEqual(self.clock.next_due_ms, T + 2 * HOUR)
        self.actor.close(T + HOUR + 12)
        self.start(HOUR + 50)
        self.tick(HOUR + 30 * MINUTE)
        self.assertEqual(len(self.calls), 0)
        self.tick(2 * HOUR)
        self.assertEqual(len(self.calls), 1)
        self.answer(2 * HOUR + 10, **decline())
        self.assertEqual(self.clock.next_due_ms, T + 2 * HOUR + 30 * MINUTE)
        self.finish(2 * HOUR + 30)

    def test_volume_break_is_only_one_reassessment_and_never_an_order(self):
        self.bars({1: (48250, 2, "complete"), 3: (48240, 4, "complete")})
        self.answer(10, **NONE)
        self.tick(5 * MINUTE, 48000)
        self.assertEqual(len(self.calls), 1)
        self.tick(15 * MINUTE, 48250)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.actor.plan_run.question["reasons"], ["PLAN_STRUCTURE"])
        self.assertIn("15m放量收盘", self.calls[-1]["messages"][-1]["content"])
        self.assertFalse(self.actor.state.orders)
        self.answer(15 * MINUTE + 10, **decline())
        self.tick(30 * MINUTE)
        self.answer(30 * MINUTE + 10, **NONE)
        self.tick(45 * MINUTE, 48240)
        self.assertEqual(len(self.calls), 3)
        self.finish(45 * MINUTE + 4)

    def test_incomplete_or_no_increase_in_volume_is_not_a_breakout_wake(self):
        self.bars({1: (51000, 8, "partial"), 3: (51000, 1, "complete")})
        self.answer(10, **NONE)
        self.tick(15 * MINUTE, 51000)
        self.assertEqual(len(self.calls), 1)
        self.tick(30 * MINUTE)
        self.answer(30 * MINUTE + 10, **NONE)
        self.assertEqual(self.clock.cadence.quiet, 1)
        self.tick(45 * MINUTE, 51000)
        self.assertEqual(len(self.calls), 2)
        self.finish(45 * MINUTE + 3)

    def test_structure_wake_then_authorized_short_fills_before_ai_notification(self):
        self.bars({1: (48250, 2, "complete")})
        self.answer(10, **NONE)
        at = 15 * MINUTE
        self.tick(at, 48250)
        self.assertEqual(self.actor.plan_run.question["reasons"], ["PLAN_STRUCTURE"])
        self.assertFalse(self.actor.state.orders)
        order = short() | dict(limit_px="48245", qty="0.03", adds=[], no_add_reason="仅做首仓",
                               targets=[dict(limit_px="47000", share_bps=10000, execution="GTC")])
        self.answer(at + 10, **order)
        self.tick(at + 150, 48250)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(len(self.actor.state.fills), 1)
        self.assertLess(self.actor.state.account.qty, 0)
        self.assertEqual(self.actor.state.plan.stop, 50700)
        self.tick(at + 1200, 48250)
        self.assertEqual([c["attribution"]["purpose"] for c in self.calls], ["PLAN", "PLAN", "HOLD"])
        self.assertEqual(self.calls[-1]["management"]["reason"], "ENTRY")
        self.finish(at + 1203)

    def test_quiet_market_resumes_half_hours_when_range_breaks_without_volume(self):
        self.bars({5: (48250, 1, "complete")})
        for at in (0, 30 * MINUTE, HOUR):
            if at:
                self.tick(at)
            self.answer(at + 10, **NONE)
        self.assertEqual(self.clock.next_due_ms, T + 2 * HOUR)
        self.tick(HOUR + 15 * MINUTE, 48250)
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.clock.next_due_ms, T + HOUR + 30 * MINUTE)
        self.tick(HOUR + 30 * MINUTE)
        self.assertEqual(len(self.calls), 4)
        self.finish(HOUR + 30 * MINUTE + 2)

    def test_close_and_structure_share_one_request(self):
        self.bars({1: (51000, 2, "complete")})
        self.answer(10, **decline(blocker="EVIDENCE", await_close="15m"))
        self.tick(15 * MINUTE, 51000)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.actor.plan_run.question["reasons"], ["PLAN_EVIDENCE", "PLAN_STRUCTURE"])
        self.finish(15 * MINUTE + 3)

    def test_market_invalidation_replans_once_after_settlement_not_on_every_tick(self):
        order = pullback(limit_px="49520", stop_mark_px="48200",
                         trigger=dict(operator=">=", value="49510", ttl_ms=1200000))
        self.answer(10, **order)
        self.assertTrue(self.actor.state.plan)
        self.tick(500, 48299)
        self.tick(700, 48298)
        self.assertFalse(self.actor.state.plan)
        self.assertEqual(len(self.calls), 1)
        self.assertIn("PLAN_INVALID", self.clock.last_miss)
        self.assertEqual(self.clock.next_due_ms, T + 5 * MINUTE)
        self.tick(5 * MINUTE)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.actor.plan_run.question["reasons"], ["PLAN_REASSESS", "PLAN_MISS"])
        self.answer(5 * MINUTE + 10, **order)
        self.assertTrue(self.actor.state.plan)
        self.tick(5 * MINUTE + 500, 48299)
        self.tick(5 * MINUTE + 700, 48298)
        self.tick(11 * MINUTE)
        self.assertFalse(self.actor.state.plan)
        self.assertEqual(len(self.calls), 2)
        self.finish(11 * MINUTE + 2)

    def test_stop_before_first_fill_is_not_a_closed_trade(self):
        self.answer(10, **pullback(limit_px="49520", trigger=dict(operator=">=", value="49510", ttl_ms=1200000)))
        self.tick(500, 48299)
        self.assertIn('"reason":"STOP"', self.clock.last_miss)
        self.tick(5 * MINUTE)
        self.assertEqual(self.actor.plan_run.question["reasons"], ["PLAN_REASSESS", "PLAN_MISS"])
        self.assertFalse(self.actor.state.fills or self.actor.state.rounds or self.clock.close)
        self.finish(5 * MINUTE + 3)

    def test_expiry_only_replans_early_with_changed_structure(self):
        self.bars({1: (51000, 2, "complete")})
        self.answer(10, **breakout(trigger=dict(operator="<=", value="49420", ttl_ms=16 * MINUTE)))
        self.assertTrue(self.actor.state.plan)
        for ms in range(3000, 16 * MINUTE, 3000):
            self.tick(ms)
        self.assertEqual(len(self.calls), 1)
        self.tick(16 * MINUTE + 15)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.actor.plan_run.question["reasons"], ["PLAN_STRUCTURE", "PLAN_MISS"])
        self.assertFalse(self.actor.state.fills)
        self.finish(16 * MINUTE + 20)

    def test_deadline_merge_and_legacy_checkpoint(self):
        self.assertEqual(regular(T + 29 * MINUTE), T + HOUR)
        self.assertEqual(regular(T + 58 * MINUTE), T + HOUR + 30 * MINUTE)
        self.assertEqual(regular(T + 10 * MINUTE), T + 30 * MINUTE)
        self.assertEqual(regular(T + 10 * MINUTE, quiet=True), T + HOUR)
        self.answer(10, **NONE)
        old = self.clock.checkpoint()
        old.pop("cadence")
        old["scan"] = T + HOUR - 10 * MINUTE
        clock = PlanClock(**old)
        clock.observe(None, self.actor.state, [], {}, [], self.actor.market, {})
        self.assertEqual(clock.next_due_ms, T + 30 * MINUTE)
        self.finish(50)

    def test_break_and_regular_scan_share_one_call_at_the_grid(self):
        self.bars({2: (48250, 2, "complete")})
        self.answer(10, **NONE)
        self.tick(15 * MINUTE)
        self.tick(30 * MINUTE, 48250)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.actor.plan_run.question["reasons"], ["SCHEDULED", "PLAN_STRUCTURE"])
        self.assertEqual(self.clock.scan, T + HOUR)
        self.finish(30 * MINUTE + 3)

    def test_miss_due_near_next_scan_is_merged_not_retried(self):
        self.answer(10, **pullback(limit_px="49520", trigger=dict(operator=">=", value="49510", ttl_ms=1200000)))
        self.clock.scan = T + 8 * MINUTE
        self.tick(500, 48299)
        self.tick(5 * MINUTE)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.clock.next_due_ms, T + 8 * MINUTE)
        self.tick(8 * MINUTE)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.actor.plan_run.question["reasons"], ["SCHEDULED", "PLAN_REASSESS", "PLAN_MISS"])
        self.finish(8 * MINUTE + 4)
