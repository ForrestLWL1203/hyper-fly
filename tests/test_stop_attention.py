"""A settled position stop requests one new decision, never an automatic entry."""

from decimal import Decimal as D
from unittest import TestCase

from fly.decision.context import Frozen
from fly.decision.prompt import render
from fly.market.model import canonical
from fly.wake import WakeScheduler
from tests import test_ioc_attention as ioc
from tests.market.test_paper import T, book, mark
from tests.test_decision_order_plan import PLAN
from tests.test_gtc_matching import Crossing


class StopAttentionTests(TestCase):
    def paper(self, *, tp=False, short=False):
        p = ioc.IocAttentionTests()
        self.addCleanup(p.doCleanups)
        p.setUp()
        if short:
            p.answer(10, "OPEN", direction="SHORT", limit_px="47995", plan=dict(PLAN, stop_mark_px="48500"))
            p.advance(111)
        else:
            p.open(tp=tp)
        return p

    def test_stop_retires_position_watch_and_waits_for_final_guard_fill(self):
        p = self.paper(tp=True)
        p.answer(220, "WAIT", watch=[dict(metric="price", operator="<=", value="47520")])
        p.quote(300, 47490, "0.003")
        self.assertTrue(p.db.state.live())
        p.advance(401)
        self.assertEqual(p.db.state.account.qty, D("0.007"))
        self.assertEqual(len(p.worker.requests), 2)
        p.quote(500, 47400)
        self.assertFalse(p.db.state.account.qty or p.db.state.plan or p.db.state.live())
        self.assertEqual(p.actor.log["wake"]["reasons"], ["STOP_RESULT"])
        self.assertEqual(len(p.worker.requests), 3)
        self.assertIn("止损后复核", p.prompt())
        self.assertIn("OPEN", p.worker.requests[-1]["actions"])
        self.assertNotIn("先裁决原候选", p.prompt())
        self.assertNotIn("对照上轮review判断变化", p.prompt())
        p.answer(510, "WAIT")
        p.quote(600, 47435)
        self.assertEqual(len(p.worker.requests), 3)
        self.assertEqual(p.actor.scheduler.next_due_ms, T + 900510)
        p.finish(630)
        p.start(650)
        p.quote(660, 47433)
        self.assertEqual(p.actor.log["wake"]["reasons"], ["RECOVERY"])
        self.assertEqual(len(p.worker.requests), 1)
        self.assertNotIn("已止损回合原开仓依据", p.prompt())
        p.finish(700)

    def test_opening_evidence_survives_unanswered_stop_but_expires_on_ack(self):
        p = ioc.IocAttentionTests()
        self.addCleanup(p.doCleanups)
        p.setUp()
        p.answer(10, "OPEN", plan=PLAN, why="前高收复后持续放量", invalid_if="失守47500",
                 basis_tf="4h", horizon_min=90)
        p.advance(111)
        p.answer(120, "WAIT", why="支撑还在", review="留意承接")
        p.quote(200, 47490)
        p.advance(301)

        def check_review():
            facts = p.actor.pending.ticket.frame.facts
            self.assertIsNone(facts["opening"])
            self.assertIsNone(facts["plan_id"])
            self.assertFalse(facts["held"])
            self.assertEqual(facts["stop_review"], dict(
                why="前高收复后持续放量", invalid_if="失守47500", basis_tf="4h", horizon_min=90,
            ))
            for term in ("前高收复后持续放量", "失守47500", "回合已结束(止损)", "成交均价",
                         "同向须见", "反向须有独立依据", "可立即OPEN", "仍WAIT写具体缺口"):
                self.assertIn(term, p.prompt())

        check_review()
        p.finish(320)
        p.start(350)
        p.quote(360, 47510)
        check_review()
        p.answer(370, "WAIT")
        p.finish(390)
        p.start(410)
        p.quote(420, 47520)
        self.assertNotIn("stop_review", p.actor.pending.ticket.frame.facts)
        self.assertNotIn("前高收复后持续放量", p.prompt())
        self.assertIn("同向重入须有新依据", p.prompt())
        p.finish(430)

    def test_compact_holding_keeps_evidence_and_old_frames_keep_original_guidance(self):
        p = self.paper()
        facts = p.actor.pending.ticket.frame.facts
        self.assertEqual(facts.pop("compact_guidance"), 1)
        original = render(Frozen(canonical(facts)))["messages"][-1]["content"]
        self.assertIn("你自主判断提前止损", original)
        self.assertLess(len(p.prompt()), len(original))
        for term in ("实际均价和余仓", "压力退出净", "plan_state", "无需等止损", "WAIT", "review"):
            self.assertIn(term, p.prompt())
        p.finish(130)

    def test_late_worker_never_reenters_or_revives_the_old_position_prompt(self):
        for released in (180, 250):
            with self.subTest(released=released):
                p = self.paper()
                p.quote(130, 47490)
                self.assertTrue(p.worker.cancelled)
                p.advance(released - 1)
                p.worker.answer("ADD", held=True)
                p.advance(released)
                p.advance(released + 1)
                if released < 230:
                    self.assertEqual(len(p.worker.requests), 2)
                p.advance(260)
                self.assertEqual(len(p.worker.requests), 3)
                self.assertEqual(p.actor.log["wake"]["reasons"], ["STOP_RESULT"])
                self.assertNotIn("按实仓管理", p.prompt())
                self.assertFalse(p.db.state.account.qty or p.db.state.live())
                self.assertEqual(len(p.db.state.fills), 2)
                p.finish(270)

    def test_new_decision_can_immediately_trade_either_side(self):
        for side, limit, stop, qty in (("LONG", "47495", "46900", "0.01"),
                                       ("SHORT", "47485", "48000", "-0.01")):
            with self.subTest(side=side):
                p = self.paper()
                p.answer(120, "WAIT")
                p.quote(200, 47490)
                p.advance(301)
                self.assertFalse(p.actor.cooldown.blocked)
                p.answer(310, "OPEN", direction=side, limit_px=limit, plan=dict(PLAN, stop_mark_px=stop))
                p.advance(411)
                self.assertEqual(p.db.state.account.qty, D(qty))
                self.assertEqual(p.db.state.plan.stop, D(stop))
                p.finish(430)

    def test_paused_guard_still_exits_without_requesting_a_new_trade(self):
        p = self.paper()
        p.answer(120, "WAIT")
        p.actor.control("pause", T + 130)
        p.advance(131)
        p.answer(140, "WAIT")
        p.quote(200, 47490)
        p.advance(301)
        self.assertEqual(p.db.state.rounds[-1]["reason"], "STOP")
        self.assertEqual(p.db.state.mode, "PAUSED")
        self.assertEqual(len(p.worker.requests), 3)
        self.assertIsNone(p.actor.scheduler.next_due_ms)
        p.finish(320)

    def test_resuming_after_a_paused_stop_discards_stale_fill_instructions(self):
        p = self.paper()
        p.actor.control("pause", T + 130)
        p.advance(131)
        p.quote(200, 47490)
        p.advance(301)
        p.worker.answer("WAIT", held=True)
        p.advance(310)
        p.advance(311)
        p.actor.control("resume", T + 330)
        p.advance(331)
        self.assertIn("已止损回合原开仓依据", p.prompt())
        self.assertNotIn("按实仓管理", p.prompt())
        self.assertNotIn("首仓执行结束", p.prompt())
        p.finish(340)

    def test_liquidation_during_stop_preserves_the_independent_review_timer(self):
        p = self.paper(short=True)
        p.advance(131, mark(130, "48600"), book(130, "48599", "48601", sell_qty="0.003"))
        p.worker.answer("WAIT", held=True)
        p.advance(135)
        p.advance(231)
        self.assertEqual(p.db.state.account.qty, D("-0.007"))
        p.advance(251, mark(250, "800000"), book(250, "799999", "800001"))
        p.advance(451)
        self.assertEqual(p.db.state.rounds[-1]["reason"], "LIQUIDATION")
        self.assertTrue(p.actor.cooldown.blocked)
        self.assertIsNotNone(p.actor.scheduler.next_due_ms)
        self.assertEqual(len(p.worker.requests), 2)
        p.finish(500)

    def test_receipt_reconciliation_and_checkpoint_are_one_edge(self):
        p = Crossing("1")
        scheduler = WakeScheduler()
        for at, facts in (
            (1200, [("Receipt", dict(order_id="open/a", cumulative_qty="0.015"))]),
            (1300, [("Mark", dict(mark="98900"))]),
            (1400, []),
        ):
            records = p.tick(at, *facts)
            self.assertIsNone(scheduler.observe(p.s, records))
        self.assertFalse(p.s.account.qty)
        self.assertTrue(p.s.receipts)
        scheduler = WakeScheduler.from_dict(scheduler.to_dict())
        records = p.tick(1500, ("Receipt", dict(order_id="open/a", cumulative_qty="0.02")))
        wake = scheduler.observe(p.s, records)
        self.assertEqual(wake["reasons"], ["STOP_RESULT"])
        self.assertTrue(wake["urgent"])
        resumed = WakeScheduler.from_dict(scheduler.to_dict())
        self.assertIsNone(resumed.observe(p.s, records))
        records = p.tick(1600)
        self.assertIsNone(resumed.observe(p.s, records))
