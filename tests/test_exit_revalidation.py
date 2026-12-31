"""Concurrent fills can narrow an in-flight ticket to a full exit, never expand it."""

from decimal import Decimal as D
from unittest import TestCase

from fly.runtime.worker import Completion
from tests import test_ioc_attention as ioc
from tests.market.test_paper import T, book, gap, mark, trade
from tests.test_decision_order_plan import PLAN, maker
from tests.test_decision_protocol import raw


def settlement(at):
    return at, "settlement", dict(settlement_ms=T + at - 10, rate="0.0001", oracle_px="48000")


class ExitRevalidationTests(TestCase):
    def paper(self):
        p = ioc.IocAttentionTests()
        self.addCleanup(p.doCleanups)
        p.setUp()
        return p

    def result(self, p):
        return [log["result"] for _, log in p.db.decision_log() if "result" in log][-1]

    def target(self, p, qty="0.004"):
        p.open(tp=True)
        depth = book(260)
        depth[2]["asks"].append(["48400", "1"])
        p.advance(261, depth)
        sale = 350, "trade", dict(tid="partial", px="48501", side="BUY", qty=qty)
        p.advance(351, sale, book(350))
        self.assertEqual(p.db.state.account.qty, D("0.01") - D(qty))

    def test_partial_take_profit_keeps_exit_only_through_batched_wake(self):
        p = self.paper()
        self.target(p)
        p.advance(1351)
        self.assertFalse(p.worker.cancelled)
        self.assertEqual(len(p.worker.requests), 2)
        p.answer(1500, "CLOSE", qty="0.01")
        r = self.result(p)
        note = r["notes"]["exit_rebind"]
        self.assertEqual(D(note["original_qty"]), D("0.01"))
        self.assertEqual(D(note["current_qty"]), D("0.006"))
        self.assertLess(note["original_version"], note["current_version"])
        self.assertEqual(note["current_version"], r["account_version"])
        p.advance(1601)
        self.assertFalse(p.db.state.account.qty)
        self.assertEqual(p.db.state.fills[-1]["qty"], D("0.006"))
        self.assertEqual(len(p.worker.requests), 2)
        p.finish(1620)

    def test_add_fill_during_inference_resizes_only_explicit_full_exit(self):
        p = self.paper()
        p.open()
        p.answer(120, "ADD", legs=[maker(px) for px in (47900, 47800)])

        def deep(at):
            row = book(at)
            row[2]["bids"].extend([[str(x), "1"] for x in (47900, 47800)])
            return row

        p.advance(261, deep(260))
        p.advance(451, trade(450, "first", "1", "47895"), deep(450))
        item = p.worker.requests[-1]
        self.assertEqual(p.db.state.account.qty, D("0.011"))
        p.advance(501, trade(500, "second", "1", "47795"), deep(500))
        self.assertEqual(p.db.state.account.qty, D("0.012"))
        self.assertFalse(p.worker.cancelled)
        p.worker.ready = Completion("d-" + item["snapshot_hash"], "CANDIDATE", raw(dict(
            id=item["id"], action="CLOSE", execution="MARKET", why="test", plan_state="invalid", next_min=5)))
        p.advance(510)
        p.advance(611)
        self.assertFalse(p.db.state.account.qty)
        self.assertEqual(p.db.state.fills[-1]["qty"], D("0.012"))
        self.assertEqual(len(p.worker.requests), 3)
        p.finish(630)

    def test_maker_review_during_close_latency_does_not_spawn_a_second_call(self):
        for at in (1300, 1350):
            with self.subTest(at=at):
                p = self.paper()
                self.target(p)
                p.answer(at, "CLOSE")
                p.advance(1550)
                self.assertFalse(p.db.state.account.qty)
                self.assertEqual(len(p.worker.requests), 2)
                self.assertEqual(p.actor.scheduler.next_due_ms, T + at + 900000)
                p.finish(1560)

    def test_inflight_other_actions_are_rejected_with_fresh_followup(self):
        for action, fields in (
            ("ADD", dict(qty="0.001")), ("REDUCE", dict(qty="0.001")),
            ("CLOSE", dict(legs=[dict(qty="0.01", execution="IOC", limit_px="47990")])),
            ("CLOSE", dict(qty="0.01", execution="GTC", limit_px="48500")),
            ("WAIT", {}),
        ):
            with self.subTest(action=action, fields=fields):
                p = self.paper()
                self.target(p)
                p.advance(1351)
                p.worker.answer(action, held=True, **fields)
                p.advance(1500)
                p.advance(1501)
                self.assertEqual(self.result(p)["reason"], "STALE_REQUEST")
                p.quote(1510)
                self.assertEqual(len(p.worker.requests), 3)
                self.assertEqual(p.db.state.account.qty, D("0.006"))
                self.assertEqual(len(p.db.state.live()), 1)
                p.finish(1630)

    def test_admission_waits_for_same_cut_fill_and_new_book(self):
        p = self.paper()
        p.open(tp=True)
        depth = book(260)
        depth[2]["asks"].append(["48400", "1"])
        p.advance(261, depth)
        p.worker.answer("CLOSE", held=True)
        p.advance(350)
        sale = 350, "trade", dict(tid="partial", px="48501", side="BUY", qty="0.004")
        p.advance(352, sale, book(350))
        self.assertEqual(self.result(p)["outcome"], "APPROVED")
        self.assertEqual(self.result(p)["response_ms"], T + 350)
        p.advance(460)
        self.assertFalse(p.db.state.account.qty)
        self.assertEqual(p.db.state.fills[-1]["qty"], D("0.006"))
        p.finish(470)

    def test_settlement_during_and_at_response_cut_does_not_change_risk_intent(self):
        for simultaneous in (False, True):
            with self.subTest(simultaneous=simultaneous):
                p = self.paper()
                p.open()
                p.advance(501, settlement(500))
                p.worker.answer("CLOSE", held=True)
                p.advance(600)
                p.advance(710, *([settlement(600)] if simultaneous else []))
                self.assertEqual(self.result(p)["outcome"], "APPROVED")
                self.assertEqual(len(p.db.state.funding), 1 + simultaneous)
                self.assertFalse(p.db.state.account.qty)
                p.finish(730)

    def test_noop_funding_preserves_flat_wait_only(self):
        for action in ("WAIT", "OPEN"):
            with self.subTest(action=action):
                p = self.paper()
                p.advance(101, settlement(100))
                p.worker.answer(action, **(dict(plan=PLAN) if action == "OPEN" else dict(next_min=30)))
                p.advance(110)
                p.advance(111)
                self.assertEqual(self.result(p)["outcome"], "ACCEPTED" if action == "WAIT" else "REJECTED")
                self.assertFalse(p.db.state.orders)
                self.assertEqual(p.db.state.funding[-1]["amount"], 0)
                p.finish(120)

    def test_recovered_book_gap_preserves_close_only_with_fresh_depth(self):
        for action in ("CLOSE", "ADD"):
            with self.subTest(action=action):
                p = self.paper()
                p.open()
                p.advance(4501, mark(2000), mark(4000), book(4500))
                self.assertTrue(p.db.state.plan.uncertain)
                self.assertFalse(p.db.state.gaps)
                p.worker.answer(action, held=True, ttl_ms=10000)
                p.advance(4600)
                p.advance(4701)
                self.assertEqual(self.result(p)["outcome"], "APPROVED" if action == "CLOSE" else "REJECTED")
                self.assertEqual(p.db.state.account.qty, D("0") if action == "CLOSE" else D("0.01"))
                p.finish(4800)

    def test_unrecovered_gap_never_approves_exit(self):
        p = self.paper()
        p.open()
        p.advance(501, gap(500, "book"))
        p.worker.answer("CLOSE", held=True)
        p.advance(510)
        p.advance(3000)
        self.assertEqual(self.result(p)["outcome"], "REJECTED")
        self.assertEqual(len(p.db.state.fills), 1)
        self.assertEqual(p.db.state.plan.stop, D("47500"))
        p.finish(3001)

    def test_mark_loss_alert_can_recover_but_cannot_replace_a_triggered_stop(self):
        for stopped in (False, True):
            with self.subTest(stopped=stopped):
                p = self.paper()
                p.open()
                p.advance(501, gap(500, "context"))
                self.assertIn("MARK_GAP_PROTECTION", [r["kind"] for r in p.db.records()])
                if stopped:
                    for ms in (600, 1600, 2600):
                        p.advance(ms + 1, book(ms, "47449", "47451"))
                p.worker.answer("CLOSE", held=True)
                p.advance(2650)
                p.advance(2800, gap(2660, "context", False), mark(2680), book(2680))
                self.assertFalse(p.db.state.account.qty)
                self.assertEqual(self.result(p)["outcome"], "REJECTED" if stopped else "APPROVED")
                self.assertEqual(len(p.db.state.fills), 2)
                p.finish(2900)

    def test_other_wakes_and_full_target_remain_hard_fences(self):
        p = self.paper()
        self.target(p)
        self.assertFalse(p.actor._recheck.absorbs(dict(observations=[])))
        p.actor.alarm = (T + 400, "RECOVERY")
        p.advance(401)
        self.assertEqual(self.result(p)["reason"], "STALE_REQUEST")
        self.assertEqual(len(p.worker.cancelled), 1)
        p.finish(500)
        p = self.paper()
        self.target(p, qty="0.01")
        self.assertEqual(self.result(p)["reason"], "STALE_REQUEST")
        self.assertTrue(p.worker.cancelled)
        p.worker.answer("CLOSE", held=True)
        p.advance(510)
        p.advance(620)
        self.assertFalse(p.db.state.account.qty)
        self.assertEqual(len(p.db.state.fills), 2)
        p.finish(650)

    def test_newer_control_stop_or_elapsed_ttl_preempts_exit(self):
        for kind in ("pause", "stop", "ttl", "deadline"):
            with self.subTest(kind=kind):
                p = self.paper()
                self.target(p)
                item = p.worker.requests[-1]
                if kind == "pause":
                    p.actor.control("pause", T + 450)
                if kind == "stop":
                    p.quote(450, 47450)
                if kind == "deadline":
                    for ms in range(1000, 33000, 1000):
                        p.quote(ms)
                    self.assertEqual(self.result(p)["reason"], "REPLY_TIMEOUT")
                    self.assertIn("d-" + item["snapshot_hash"], p.worker.cancelled)
                    p.finish(33000)
                    continue
                p.worker.answer("CLOSE", held=True, ttl_ms=100 if kind == "ttl" else 5000)
                p.advance(510)
                p.advance(650)
                self.assertEqual(self.result(p)["outcome"], "REJECTED")
                if kind == "stop":
                    self.assertEqual(p.db.state.rounds[-1]["reason"], "STOP")
                else:
                    self.assertEqual(p.db.state.account.qty, D("0.006"))
                p.finish(680)
