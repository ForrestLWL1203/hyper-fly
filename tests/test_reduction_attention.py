"""One fresh review of real reductions, without per-print model requests."""

from decimal import Decimal as D
from unittest import TestCase

from fly.runtime.worker import Completion
from fly.wake import WakeScheduler
from tests import test_ioc_attention as ioc
from tests.market.test_paper import T, book, mark
from tests.test_decision_checkpoint import restart
from tests.test_decision_order_plan import PLAN
from tests.test_decision_protocol import raw
from tests.test_execution_plan import manage
from tests.test_reduce_priority import SlowCancel


def target(px):
    return dict(execution="GTC", qty="0.002", limit_px=str(px), rest_ttl_ms=120000)


class ReductionAttentionTests(TestCase):
    def paper(self, *, ladder=False):
        p = ioc.IocAttentionTests()
        self.addCleanup(p.doCleanups)
        p.setUp()
        if ladder:
            targets = [dict(qty="0.001", limit_px=str(49000 + i * 50))
                       for i in range(10)]
            p.answer(10, "OPEN", plan=dict(PLAN, take_profits=targets))
            p.advance(111)
            self.assertEqual(len(p.worker.requests), 1)
            p.advance(211)
        else:
            p.open()
        return p

    def reduce(self, p, legs):
        item = p.worker.requests[-1]
        reply = dict(manage(reduce=legs, next_min=15)["reply"], id=item["id"])
        p.worker.ready = Completion("d-" + item["snapshot_hash"], "CANDIDATE", raw(reply))
        p.advance(120)
        p.advance(121)
        self.assertEqual(p.actor.log["result"]["outcome"], "APPROVED")

    def maker(self, p, at, qty):
        trade = (at, "trade", dict(tid=f"t{at}", px="48045", qty=qty, side="BUY"))
        p.advance(at + 1, trade, book(at, "47999", "48050"))

    def check_result(self, p, qty):
        self.assertTrue(p.actor.log["wake"]["urgent"])
        self.assertEqual(p.actor.log["wake"]["reasons"], ["REDUCE_RESULT"])
        notice, = p.actor.log["wake"]["observations"]
        self.assertEqual(D(notice["filled"]), D(qty))
        self.assertEqual(D(notice["position"]), p.db.state.account.qty)
        self.assertIn("复核止盈覆盖及止损", p.prompt())

    def test_direct_and_managed_iocs_use_actual_total_across_prices(self):
        for combination in (False, True):
            with self.subTest(combination=combination):
                p = self.paper()
                if combination:
                    self.reduce(p, [dict(qty="0.002", limit_px="47990", execution="IOC")] * 2)
                else:
                    p.answer(120, "REDUCE", qty="0.004")
                depth = book(190, buy_qty="0.001")
                depth[2]["bids"].append(["47995", "0.01"])
                p.advance(221, depth)
                self.assertEqual(p.db.state.account.qty, D("0.006"))
                self.assertEqual(p.actor.scheduler.next_due_ms, T + 1220)
                p.actor.scheduler = restart(p.actor.scheduler)
                p.advance(1220)
                self.assertEqual(len(p.worker.requests), 2)
                p.advance(1221)
                self.check_result(p, "0.004")
                p.finish(1300)

    def test_partial_ioc_uses_existing_incomplete_notice_only(self):
        p = self.paper()
        self.reduce(p, [dict(qty="0.002", limit_px="47990", execution="IOC")] * 2)
        p.quote(190, size="0.003")
        p.advance(221)
        self.assertEqual(p.actor.log["wake"]["reasons"], ["EXIT_INCOMPLETE"])
        event, = p.actor.log["wake"]["observations"]
        self.assertEqual((D(event["filled"]), D(event["requested"])), (D("0.003"), D("0.004")))
        self.assertIsNone(p.actor.scheduler.orders.reduction_due_ms)
        p.answer(240, "WAIT")
        p.advance(1350)
        self.assertEqual(len(p.worker.requests), 3)
        p.finish(1400)

    def test_ten_targets_show_only_live_remainder_and_capacity_after_reduction(self):
        p = self.paper(ladder=True)
        self.assertEqual(len(p.db.state.live()), 10)
        p.answer(220, "REDUCE", qty="0.0025")
        p.advance(1321)
        self.check_result(p, "0.0025")
        self.assertIn("可挂减仓0.0005", p.prompt())
        self.assertIn("标记止损47500", p.prompt())
        self.assertEqual(len(p.db.state.live()), 7)
        self.assertEqual(p.db.state.account.qty, D("0.0075"))
        p.finish(1500)

    def test_restart_absorbs_pending_reduction_in_recovery(self):
        p = self.paper()
        p.answer(120, "REDUCE", qty="0.003")
        p.advance(221)
        p.finish(245)
        p.start(305)
        p.quote(360)
        self.assertEqual(p.actor.log["wake"]["reasons"], ["RECOVERY", "REDUCE_RESULT"])
        self.assertIsNone(p.actor.scheduler.orders.reduction_due_ms)
        p.answer(380, "WAIT")
        p.advance(1300)
        self.assertEqual(len(p.worker.requests), 1)
        p.finish(1400)

    def test_partial_gtc_sweep_wakes_once_and_keeps_resting_remainder(self):
        p = self.paper()
        p.answer(120, "REDUCE", execution="GTC", qty="0.006", limit_px="47990", rest_ttl_ms=120000)
        p.quote(190, size="0.001")
        p.advance(1221)
        self.check_result(p, "0.001")
        order, = p.db.state.live()
        self.assertEqual(order.remaining, D("0.005"))
        p.answer(1250, "WAIT")
        self.assertEqual(p.actor.scheduler.next_due_ms, T + 901250)
        p.finish(1300)

    def test_partial_and_complete_maker_targets_share_one_review_across_bursts(self):
        p = self.paper()
        self.reduce(p, [target(px) for px in (48010, 48020, 48030)])
        p.advance(231, book(230, "47999", "48050"))
        self.maker(p, 240, "0.001")
        self.maker(p, 250, "0.003")
        self.maker(p, 320, "0.0005")
        p.advance(1241)
        self.assertEqual(len(p.worker.requests), 3)
        self.check_result(p, "0.0045")
        # Only a full exit may survive a fill. A stale partial reduction
        # must not act or bypass the coalesced follow-up.
        self.maker(p, 1350, "0.0005")
        self.assertIsNotNone(p.actor.pending)
        p.worker.answer("REDUCE", held=True, qty="0.001")
        p.advance(1360)
        p.advance(1361)
        self.assertEqual(p.actor.log["result"]["reason"], "STALE_REQUEST")
        self.maker(p, 1470, "0.001")
        p.quote(1600)
        p.actor.scheduler = restart(p.actor.scheduler)
        self.assertEqual(len(p.worker.requests), 3)
        self.assertEqual(p.db.state.account.qty, D("0.004"))
        p.quote(1240 + p.actor.policy.stall_ms)
        self.check_result(p, "0.0015")
        self.assertEqual(len(p.worker.requests), 4)
        p.finish(31500)

    def test_exit_correction_and_fragmented_fill_share_one_fresh_request(self):
        p = self.paper()
        self.reduce(p, [target(48010)])
        p.advance(231, book(230, "47999", "48050"))
        self.maker(p, 240, "0.001")
        p.advance(1241)
        self.maker(p, 1350, "0.0005")
        p.worker.answer("CLOSE", held=True, qty="0.01")
        p.advance(1360)
        p.advance(1361)
        self.assertEqual(p.actor.log["result"]["reason"], "CLOSE_SIZE")
        self.assertEqual(p.actor.alarm, (T + 2360, "RETRY"))
        p.advance(2361)
        self.assertCountEqual(p.actor.log["wake"]["reasons"], ["REDUCE_RESULT", "RETRY"])
        self.assertEqual(p.actor.attempt, 1)
        self.assertEqual(len(p.worker.requests), 4)
        p.worker.answer("CLOSE", held=True, qty="0.01")
        p.advance(2370)
        p.advance(2371)
        self.assertEqual(p.actor.alarm[1], "RECOVERY")
        self.assertEqual(p.db.state.account.qty, D("0.0085"))
        p.finish(2400)

    def test_earlier_pause_review_absorbs_fill_and_clears_timer(self):
        p = self.paper()
        p.answer(120, "REDUCE", qty="0.004")
        p.advance(221)
        p.actor.control("pause", T + 250)
        p.advance(251)
        self.assertIn("REDUCE_RESULT", p.actor.log["wake"]["reasons"])
        self.assertNotIn("ADD", p.worker.requests[-1]["actions"])
        self.assertIsNone(p.actor.scheduler.orders.reduction_due_ms)
        p.answer(300, "WAIT")
        p.advance(1300)
        self.assertEqual(len(p.worker.requests), 3)
        p.finish(1350)

    def test_stop_during_fragmented_exit_replaces_retry_with_one_flat_review(self):
        p = self.paper()
        self.reduce(p, [target(48010)])
        p.advance(231, book(230, "47999", "48050"))
        self.maker(p, 240, "0.001")
        p.advance(1241)
        self.maker(p, 1350, "0.0005")
        p.worker.answer("CLOSE", held=True)
        p.advance(1360)
        p.advance(1361)
        self.assertEqual(p.actor.alarm, (T + 2360, "RETRY"))
        p.advance(1401, mark(1400, "47499"))
        self.assertEqual(len(p.worker.requests), 3)
        p.advance(1501)
        self.assertFalse(p.db.state.account.qty)
        self.assertIsNone(p.actor.scheduler.orders.reduction_due_ms)
        self.assertEqual(len(p.worker.requests), 4)
        self.assertEqual(p.actor.log["wake"]["reasons"], ["STOP_RESULT"])
        self.assertIsNone(p.actor.alarm)
        self.assertNotIn("复核止盈覆盖及止损", p.prompt())
        p.answer(1510, "WAIT")
        p.advance(2361)
        self.assertEqual(len(p.worker.requests), 4)
        self.assertEqual(p.actor.scheduler.next_due_ms, T + 901510)
        p.finish(2400)

    def test_stopping_drops_the_outstanding_review(self):
        p = self.paper()
        p.answer(120, "REDUCE", qty="0.004")
        p.advance(221)
        p.actor.control("stop", T + 250)
        p.advance(1300)
        self.assertFalse(p.db.state.account.qty)
        self.assertIsNone(p.actor.scheduler.orders.reduction_due_ms)
        self.assertEqual(len(p.worker.requests), 2)
        p.finish(1350)

    def test_old_journal_does_not_gain_reduction_requests(self):
        p = SlowCancel("1")
        self.assertEqual(p.s.plan.position_policy, 1)
        p.command(1200, "REDUCE", execution="IOC", qty="0.002", limit_px="99999")
        records = p.tick(1300)
        scheduler = WakeScheduler()
        self.assertIsNone(scheduler.observe(p.s, records))
        self.assertIsNone(scheduler.next_due_ms)
        self.assertNotIn("reduction", scheduler.orders.to_dict())
