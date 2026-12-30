"""Defensive trim admission and post-fill review through a real paper session."""

from decimal import Decimal
from unittest import TestCase

from fly.runtime.worker import Completion
from tests import test_ioc_attention as ioc
from tests.market.test_paper import T
from tests.test_decision_protocol import raw
from tests.test_execution_plan import manage


class TrimAttentionTests(TestCase):
    def setUp(self):
        self.paper = ioc.IocAttentionTests()
        self.addCleanup(self.paper.doCleanups)
        self.paper.setUp()
        self.paper.open()

    def submit(self, at=120, *, clear=False, stale=False):
        p = self.paper
        item = p.worker.requests[-1]
        trim = None if clear else dict(mark_px="47990", qty="0.006")
        reply = manage(trim=trim, next_min=15)["reply"]
        reply["id"] = item["id"]
        p.worker.ready = Completion("d-" + item["snapshot_hash"], "CANDIDATE", raw(reply))
        p.advance(at)
        if stale:
            # The timestamp on the model reply is valid, but the event loop
            # stalled before admitting it to the final ledger group.
            p.actor._clock = lambda: T + p.actor.feed.stale_ms + 1
        p.advance(at + 1)
        p.actor._clock = None
        result = p.actor.log["result"]
        if stale and not clear:
            self.assertEqual(result["reason"], "STALE_EXECUTION")
        else:
            self.assertEqual(result["outcome"], "APPROVED")

    def test_stale_mark_at_admission_cannot_arm_a_trigger(self):
        p = self.paper
        self.submit(stale=True)
        self.assertIsNone(p.db.state.plan.trim)
        self.assertEqual(p.db.state.plan.stop, 47500)
        p.finish(140)

    def test_removing_an_untriggered_trim_needs_no_new_mark(self):
        p = self.paper
        self.submit()
        self.assertTrue(p.db.state.plan.trim)
        p.actor.control("pause", T + 130)
        p.advance(131)
        self.submit(140, clear=True, stale=True)
        self.assertIsNone(p.db.state.plan.trim)
        self.assertEqual(p.db.state.plan.stop, 47500)
        p.finish(160)

    def test_paused_position_wakes_once_on_fill_not_on_mark_or_retry(self):
        p = self.paper
        self.submit()
        p.actor.control("pause", T + 130)
        p.advance(131)
        p.answer(140, "WAIT")
        calls = len(p.worker.requests)
        p.quote(200, 47989)
        p.advance(300)
        self.assertEqual(len(p.worker.requests), calls)
        p.advance(301)
        self.assertEqual(p.actor.log["wake"]["reasons"], ["TRIM_RESULT"])
        self.assertTrue(p.actor.log["wake"]["urgent"])
        self.assertIn("防御减仓本次实成0.006BTC", p.prompt())
        self.assertIn("目标已完成", p.prompt())
        self.assertNotIn("ADD", p.worker.requests[-1]["actions"])
        p.answer(310, "WAIT")
        p.quote(340, 47985)
        p.advance(501)
        self.assertEqual(len(p.worker.requests), calls + 1)
        self.assertEqual(p.db.state.account.qty, Decimal("0.004"))
        p.finish(510)

    def test_partial_recovery_skips_intermediate_iocs_and_reports_completion(self):
        p = self.paper
        self.submit()
        p.quote(200, 47989, "0.002")
        p.advance(301)
        self.assertEqual(p.actor.log["wake"]["reasons"], ["TRIM_RESULT"])
        self.assertIn("待程序续减0.004BTC", p.prompt())
        # Restart before the worker acknowledges the first partial receipt.
        p.finish(311)
        p.start(330)
        p.quote(345, 47989, "0.002")
        self.assertEqual(p.actor.log["wake"]["reasons"], ["RECOVERY"])
        self.assertIn("未确认历史", p.prompt())
        self.assertIn("防御减仓本次实成0.002BTC", p.prompt())
        p.answer(355, "WAIT")
        p.advance(446)
        self.assertEqual(p.db.state.account.qty, Decimal("0.006"))
        self.assertEqual(len(p.worker.requests), 1)
        p.quote(480, 47989, "0.002")
        p.advance(581)
        self.assertEqual(len(p.worker.requests), 2)
        self.assertEqual(p.actor.log["wake"]["reasons"], ["TRIM_RESULT"])
        self.assertIn("目标已完成", p.prompt())
        self.assertEqual(p.db.state.account.qty, Decimal("0.004"))
        self.assertIsNone(p.db.state.plan.trim)
        p.finish(600)

    def interrupt_review(self):
        p = self.paper
        self.submit()
        p.quote(200, 47989, "0.001")
        p.advance(301)
        self.assertEqual(p.actor.log["wake"]["reasons"], ["TRIM_RESULT"])
        p.quote(320, 47989, "0.001")
        p.advance(421)
        self.assertEqual(p.actor.log["result"]["reason"], "STALE_REQUEST")
        # The provider completed the invalidated first review anyway.
        p.worker.answer("CLOSE", held=True)
        p.advance(430)
        p.advance(431)
        self.assertEqual(len(p.worker.requests), 3)
        self.assertEqual(p.db.state.account.qty, Decimal("0.008"))
        self.assertEqual(p.actor.alarm, (T + 420 + p.actor.policy.stall_ms, "RECOVERY"))

    def test_partial_iocs_cannot_create_a_recovery_loop_while_model_is_busy(self):
        p = self.paper
        self.interrupt_review()
        for at in (450, 570, 690, 810):
            self.assertEqual(len(p.worker.requests), 3)
            p.quote(at, 47989, "0.001")
            p.advance(at + 101)
        self.assertEqual(p.db.state.account.qty, Decimal("0.004"))
        self.assertEqual(len(p.worker.requests), 4)
        self.assertEqual(p.actor.log["wake"]["reasons"], ["TRIM_RESULT"])
        self.assertIsNone(p.actor.alarm)
        p.finish(950)

    def test_interrupted_review_still_recovers_if_reduction_stalls(self):
        p = self.paper
        self.interrupt_review()
        due = 420 + p.actor.policy.stall_ms
        p.quote(due, 47989, "0.001")
        self.assertEqual(len(p.worker.requests), 4)
        self.assertEqual(p.actor.log["wake"]["reasons"], ["RECOVERY"])
        self.assertTrue(p.db.state.plan.trim_pending)
        p.finish(due + 50)

    def test_hard_stop_preempts_pending_trim_without_a_false_fill_alert(self):
        p = self.paper
        self.submit()
        p.quote(200, 47989)
        p.quote(230, 47499)
        p.advance(351)
        self.assertFalse(p.db.state.account.qty)
        self.assertEqual(p.db.state.rounds[-1]["reason"], "STOP")
        # The stop owns this exit. Neither an unfilled trim nor the price drop
        # itself should request a separate decision.
        for _, entry in p.db.decision_log():
            if "wake" in entry:
                self.assertNotIn("TRIM_RESULT", entry["wake"]["reasons"])
                self.assertNotIn("mid_10s_bps", entry["wake"]["reasons"])
        p.finish(400)
