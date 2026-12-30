"""Run the paper actor through a liquidation, receipt boundary, restart and recovery."""

from decimal import Decimal as D
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fly.market.model import Policy
from fly.runtime.audit import audit
from fly.runtime.session import LiveSession
from fly.store import Store
from fly.wake import WakePolicy
from tests.market.test_paper import SCRIPT, T, book, mark, stream, trade
from tests.test_runtime_session import Controlled


MINUTE = 60_000


class LiveCooldownTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "paper.sqlite"
        self.payload = json.loads(SCRIPT.read_text().splitlines()[0])["payload"] | dict(
            execution_version=2, risk_target=dict(mode="fixed_usd", value="500"), stale_ms=MINUTE
        )
        self.start()
        self.send(0, 48000)
        self.worker.answer("OPEN", qty="0.5")
        self.session.pulse(T + 10)
        self.session.pulse(T + 111)
        self.assertEqual(self.db.state.account.qty, D("0.5"))

    def start(self, at=0):
        self.db = self.enterContext(Store(self.path, compact=True))
        self.worker = Controlled(self.db)
        # Keep one synthetic observation per minute fresh. A nine-minute wake
        # cycle separates the normal review from the moment the lock clears.
        self.session = LiveSession(
            self.db,
            self.worker,
            start_ms=T + at,
            payload=self.payload,
            policy=Policy(book_ms=MINUTE, trade_ms=MINUTE, context_ms=MINUTE),
            wake_policy=WakePolicy(default_minutes=9),
            resume=bool(at),
        )

    def send(self, at, mid=38800, size="1"):
        rows = stream(
            mark(at, str(mid)),
            trade(at, f"p{at}", "0.001", px=str(mid)),
            book(at, str(mid - 1), str(mid + 1), buy_qty=size),
        )
        for row in rows:
            self.session.add(row)
        self.session.pulse(T + at + 1)

    def test_normal_stop_does_not_create_a_liquidation_lock(self):
        self.send(130, 47400)
        self.session.pulse(T + 231)
        self.assertFalse(self.db.state.account.qty)
        self.assertEqual(self.db.state.rounds[-1]["reason"], "STOP")
        self.assertFalse(self.session.cooldown.blocked)
        self.assertIsNone(self.db.decision_checkpoint()["cooldown"]["triggered_ms"])
        self.assertFalse(any("cooldown_transition" in log for _, log in self.db.decision_log()))
        self.session.close(T + 240)
        self.assertTrue(self.db.verify())

    def test_partial_liquidation_freezes_risk_until_flat_restart_and_scheduled_review(self):
        self.send(130, size="0.2")
        lock = self.session.cooldown
        self.assertEqual(self.db.state.plan.exit_reason, "LIQUIDATION")
        self.assertEqual(lock.triggered_ms, T + 130)
        self.assertIsNone(lock.settled_ms)
        item = self.worker.requests[-1]
        self.assertNotIn("ADD", item["actions"])
        self.assertIn("强平后禁止增险", item["messages"][-1]["content"])
        self.worker.answer("ADD", held=True, qty="0.00050", limit_px="38802")
        self.session.pulse(T + 140)
        self.session.pulse(T + 231)
        self.assertEqual(self.db.state.account.qty, D("0.3"))
        self.assertIsNone(lock.settled_ms)
        self.send(250)
        self.session.pulse(T + 351)
        self.assertFalse(self.db.state.account.qty)
        self.assertEqual(self.db.state.rounds[-1]["reason"], "LIQUIDATION")
        self.assertEqual(lock.settled_ms, T + 330)
        self.assertFalse(self.db.state.live())
        self.assertFalse(self.db.state.receipts)
        cash = self.db.state.account.cash
        self.assertGreater(cash, 0)
        self.session.close(T + 360)
        self.db.close()
        self.start(1000)
        lock = self.session.cooldown
        self.assertTrue(lock.blocked)
        self.assertEqual(lock.settled_ms, T + 330)
        for minute in range(73):
            at = 1000 + minute * MINUTE
            self.send(at)
            if minute == 30:
                self.assertEqual(lock.reason, "BASELINE_WARMUP")
            if minute == 60:
                self.assertEqual(lock.source, "supplemented")
                self.assertEqual(lock.passed, 0)
            self.assertEqual(lock.blocked, minute < 70)
            if minute < 72:
                self.assertFalse(self.worker.requests)
        (review,) = self.worker.requests
        self.assertIn("已恢复评估资格", review["messages"][-1]["content"])
        self.assertIn("OPEN", review["actions"])
        self.assertEqual(self.db.state.account.cash, cash)
        self.assertFalse(self.db.state.live())
        self.assertFalse(self.db.state.account.qty)
        self.worker.answer("WAIT")
        self.session.pulse(T + at + 10)
        self.assertTrue(self.db.decision_checkpoint()["cooldown_clear"])
        self.session.pulse(T + at + 11)
        self.session.close(T + at + 100)
        self.assertFalse(self.db.decision_checkpoint()["cooldown_clear"])
        self.assertTrue(self.db.verify())
        events = audit(self.path.parent)["timeline"]
        windows = [e for e in events if e["kind"] == "cooldown_window"]
        self.assertEqual(len(windows), 14)
        self.assertEqual(windows[-1]["passed"], 2)
        self.assertEqual(windows[-1]["metrics_bps"], windows[-1]["threshold_bps"])
        transitions = [e for e in events if e["kind"] == "liquidation_cooldown"]
        self.assertEqual(transitions[0]["reason"], "SETTLING")
        self.assertFalse(transitions[-1]["blocked"])
