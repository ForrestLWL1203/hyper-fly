"""One feedback cut per failed IOC, never an authorization to resend."""

from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.runtime.session import LiveSession
from fly.store import Store
from fly.strategies import payload
from tests.market.test_paper import T, book, mark, stream
from tests.test_decision_checkpoint import restart
from tests.test_decision_order_plan import PLAN
from tests.test_runtime_session import Controlled


class IocAttentionTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(Store(root / "ledger.sqlite", compact=True))
        self.start()
        self.quote(0)

    def start(self, at=0):
        self.worker = Controlled(self.db)
        self.actor = LiveSession(
            self.db, self.worker, start_ms=T + at, payload=payload("conservative"), resume=bool(at)
        )

    def advance(self, at, *items):
        for row in stream(*items):
            self.actor.add(row)
        self.actor.pulse(T + at)

    def quote(self, at, px=48000, size="1"):
        self.advance(at + 1, mark(at, str(px)), book(at, str(px - 1), str(px + 1), buy_qty=size))

    def answer(self, at, action, **fields):
        self.worker.answer(action, held=bool(self.db.state.account.qty), next_min=15, **fields)
        self.advance(at)
        self.advance(at + 1)
        self.assertIn(self.actor.log["result"]["outcome"], ("APPROVED", "ACCEPTED"))

    def open(self, *, tp=False):
        plan = dict(PLAN)
        if tp:
            plan["take_profit"] = dict(limit_px="48400")
        self.answer(10, "OPEN", plan=plan)
        self.advance(111)
        if tp:
            self.assertEqual(len(self.worker.requests), 1)
            self.advance(211)
        self.assertEqual(len(self.worker.requests), 2)

    def prompt(self):
        return self.worker.requests[-1]["messages"][-1]["content"]

    def finish(self, at):
        self.actor.close(T + at)
        self.assertTrue(self.db.verify())

    def test_partial_close_rechecks_actual_remaining_and_resized_tp_once(self):
        self.open(tp=True)
        self.answer(220, "CLOSE", plan_state="invalid")
        self.quote(300, 47995, "0.003")
        self.advance(320)
        self.assertEqual(len(self.worker.requests), 2)
        self.advance(321)
        self.assertEqual(len(self.worker.requests), 3)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["EXIT_INCOMPLETE"])
        for fact in ("平仓IOC实成0.003/0.01000BTC", "余量已撤", "多0.007 BTC",
                     "标记止损47500", "止盈按余仓缩量，余挂0.007BTC", "不自动补单"):
            self.assertIn(fact, self.prompt())
        self.assertNotIn("止盈已撤", self.prompt())
        self.answer(330, "WAIT")
        self.quote(400)
        self.assertEqual(self.db.state.account.qty, D("0.007"))
        target, = self.db.state.live()
        self.assertEqual((target.origin, target.remaining), ("TP", D("0.007")))
        self.assertEqual(len(self.worker.requests), 3)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 900330)
        self.finish(410)

    def test_fully_filled_exit_does_not_invite_a_new_trade(self):
        self.open()
        self.answer(120, "CLOSE")
        self.advance(221)
        self.assertFalse(self.db.state.account.qty)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 900120)
        self.finish(230)

    def test_multiple_ioc_legs_report_one_total_including_the_successful_leg(self):
        self.open()
        legs = [dict(execution="IOC", qty="0.002", limit_px="47990") for _ in range(3)]
        self.answer(120, "REDUCE", legs=legs)
        self.quote(200, 47995, "0.003")
        self.advance(221)
        self.assertEqual(len(self.worker.requests), 3)
        (obs,) = self.actor.log["wake"]["observations"]
        self.assertEqual(obs["causes"], ["IOC_REMAINDER"])
        self.assertIn("减仓IOC实成0.00300/0.00600BTC", self.prompt())
        self.assertEqual(self.db.state.account.qty, D("0.007"))
        self.finish(230)

    def test_consumed_book_waits_for_refresh_and_protects_fill_before_notifying(self):
        self.answer(10, "OPEN", plan=PLAN)
        self.advance(111, (50, "trade", dict(tid="top", px="48001", side="BUY", qty="0.00001")))
        self.assertEqual(len(self.worker.requests), 1)
        self.assertFalse(self.db.state.fills)
        self.assertEqual(len(self.db.state.live()), 1)
        self.quote(150)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["ENTRY_RESULT"])
        self.assertEqual(self.db.state.plan.stop, 47500)
        self.assertEqual(self.db.state.account.qty, D("0.01"))
        self.assertIn("首仓执行结束", self.prompt())
        self.finish(152)

    def test_zero_entry_waits_for_new_book_then_backs_off_repeated_misses(self):
        self.answer(10, "OPEN", plan=PLAN)
        self.advance(111, (50, "trade", dict(tid="top", px="48001", side="BUY", qty="0.00001")))
        self.quote(150, 48020)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertIn("开仓IOC实成0/0.01000BTC", self.prompt())
        self.assertFalse(self.db.state.account.qty)
        self.answer(160, "OPEN", plan=PLAN)
        self.quote(200, 48020)
        self.advance(261)
        self.assertEqual(len(self.db.state.live()), 1)
        self.quote(262, 48020)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 30150)
        self.finish(270)

    def test_zero_close_repeated_miss_backoff_survives_checkpoint_and_does_not_retry_order(self):
        self.open()
        self.answer(120, "CLOSE")
        self.quote(200, 47980)
        self.advance(221)
        self.assertIn("平仓IOC实成0/0.01000BTC", self.prompt())
        self.answer(230, "CLOSE")
        self.advance(331)
        self.actor.scheduler = restart(self.actor.scheduler)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 5220)
        for at in (2000, 4000):
            self.quote(at, 47980)
        self.advance(5220)
        self.assertEqual(len(self.worker.requests), 3)
        self.advance(5221)
        self.assertEqual(len(self.worker.requests), 4)
        self.assertIn("4890ms前", self.prompt())
        self.assertEqual(len(self.db.state.orders), 3)
        self.answer(5230, "CLOSE")
        self.advance(5331)
        self.assertEqual(self.actor.scheduler.next_due_ms, T + 35220)
        self.assertEqual(self.db.state.account.qty, D("0.01"))
        self.finish(5340)

    def test_full_exit_escalation_after_missed_trim_preempts_backoff(self):
        self.open()
        self.answer(120, "REDUCE", qty="0.005")
        self.quote(200, 47980)
        self.advance(221)
        self.assertIn("减仓IOC实成0/0.00500BTC", self.prompt())
        self.answer(230, "CLOSE")
        self.advance(331)
        self.assertEqual(len(self.worker.requests), 4)
        self.assertIn("平仓IOC实成0/0.01000BTC", self.prompt())
        self.finish(340)

    def test_pending_backoff_merges_into_restart_handoff_without_second_wake(self):
        self.open()
        self.answer(120, "CLOSE")
        self.quote(200, 47980)
        self.advance(221)
        self.answer(230, "CLOSE")
        self.advance(331)
        self.finish(350)
        self.start(400)
        self.quote(450)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertIn("平仓IOC实成0/0.01000BTC", self.prompt())
        self.answer(460, "WAIT")
        for at in (2000, 4000, 5500):
            self.quote(at)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertEqual(self.db.state.account.qty, D("0.01"))
        self.finish(5510)

    def test_paused_account_manages_residual_but_stop_never_dispatches(self):
        self.open()
        self.answer(120, "WAIT")
        self.actor.control("pause", T + 130)
        self.advance(131)
        self.answer(140, "CLOSE")
        self.quote(200, 47980)
        self.advance(241)
        self.assertEqual(self.actor.log["wake"]["reasons"], ["EXIT_INCOMPLETE"])
        self.assertNotIn("ADD", self.worker.requests[-1]["actions"])
        self.assertIn("CLOSE", self.worker.requests[-1]["actions"])
        calls = len(self.worker.requests)
        self.worker.answer("CLOSE", held=True)
        self.advance(250)
        self.actor.control("stop", T + 250)
        self.advance(251)
        self.assertEqual(self.actor.log["result"]["reason"], "STALE_REQUEST")
        self.quote(300, 47980, "0.003")
        self.advance(351)
        self.assertEqual(self.db.state.account.qty, D("0.007"))
        self.quote(400)
        self.advance(501)
        self.assertFalse(self.db.state.account.qty)
        self.assertEqual(self.db.state.mode, "STOPPED")
        self.assertEqual(len(self.worker.requests), calls)
        self.finish(510)
