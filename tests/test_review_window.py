"""Real session replay across a fixed Beijing noon, with a local reply worker."""

from datetime import datetime, timezone
from decimal import Decimal as D
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fly.review.brief import boundary, window
from fly.review.prompt import render
from fly.runtime.session import LiveSession
from fly.store import Store
from tests.market.test_paper import SCRIPT, T, book, mark, settlement, stream
from tests.test_runtime_session import Controlled


NOON = int(datetime(2027, 1, 15, 4, tzinfo=timezone.utc).timestamp()) * 1000
HOUR = 3_600_000
QTY = D("0.01")
RATE = D("0.00045")
ENTRY_FEE = QTY * 48001 * RATE


class WindowTests(unittest.TestCase):
    def start(self, offset, *, resume=False):
        if resume:
            self.session.abort()
            self.db.close()
        else:
            self.path = Path(self.enterContext(TemporaryDirectory())) / "paper.sqlite"
        self.db = self.enterContext(Store(self.path, compact=True))
        self.worker = Controlled(self.db)
        self.session = LiveSession(
            self.db,
            self.worker,
            start_ms=NOON + offset,
            resume=resume,
            payload=json.loads(SCRIPT.read_text().splitlines()[0])["payload"]
            | dict(execution_version=2),
        )
        self.feed(offset)

    def feed(self, offset, mid=48000):
        at = NOON + offset - T
        for row in stream(mark(at, str(mid)), book(at, str(mid - 1), str(mid + 1))):
            self.session.add(row)
        self.session.pulse(NOON + offset + 1)
        self.assertTrue(self.worker.busy)

    def answer(self, offset, action, **fields):
        # Stamp the reply at +10ms. A taker order reaches the book at +110ms.
        self.worker.answer(action, **fields)
        self.session.pulse(NOON + offset + 10)
        self.session.pulse(NOON + offset + 111)

    def test_beijing_calendar_and_incomplete_window(self):
        midnight = NOON - 12 * HOUR
        self.assertEqual(boundary(NOON - 1), midnight)
        self.assertEqual(boundary(NOON), NOON)
        self.assertEqual(boundary(NOON + 12 * HOUR - 1), NOON)
        self.assertEqual(boundary(NOON + 12 * HOUR), NOON + 12 * HOUR)
        self.assertEqual(boundary(NOON, hours=24), midnight)
        with self.assertRaisesRegex(ValueError, "INVALID_REVIEW_PERIOD"):
            boundary(NOON, hours=7)
        self.start(-1000)
        self.session.close(NOON - 1)
        with self.assertRaisesRegex(ValueError, "INCOMPLETE_REVIEW_WINDOW"):
            window(self.db, end_ms=NOON)
        with self.assertRaisesRegex(ValueError, "INVALID_REVIEW_PREVIEW"):
            window(self.db, preview=True, end_ms=NOON)
        preview = window(self.db, preview=True)
        self.assertTrue(preview["preview"])
        self.assertTrue(preview["stats"]["partial"])
        self.assertEqual((preview["start_ms"], preview["end_ms"]), (midnight, NOON))

    def test_response_at_noon_counts_once_even_if_request_was_before_noon(self):
        self.start(-10)
        self.answer(-10, "WAIT")
        self.session.close(NOON + 120)
        before, after = window(self.db), window(self.db, preview=True)
        self.assertFalse(before["preview"])
        self.assertEqual(before["stats"]["decisions"], 0)
        self.assertEqual(before["waits"], [])
        self.assertEqual(after["stats"]["decisions"], 1)
        self.assertEqual(after["waits"][0]["first_ms"], NOON)
        self.assertEqual(after["end_ms"], NOON + 121)

    def test_recovery_result_belongs_to_real_restart_time_not_backdated_execution_gap(self):
        for offset in (-1, 0, 100):
            with self.subTest(resumed_ms=NOON + offset):
                self.start(-2000)
                self.assertIsNotNone(self.db.decision_checkpoint()["in_flight"])
                # The guard gap is intentionally backdated to the next simulated millisecond.
                # The orphan and the outage become known only when the process resumes.
                self.start(offset, resume=True)
                self.answer(offset, "WAIT")
                self.session.close(NOON + offset + 120)
                before = window(self.db, end_ms=NOON)["stats"]
                after = window(self.db, preview=True)["stats"]
                for stats, interrupted, waits in ((before, offset < 0, 0), (after, offset >= 0, 1)):
                    self.assertEqual(stats["interruptions"], int(interrupted))
                    self.assertEqual(stats["rejected"], {"INTERRUPTED": 1} if interrupted else {})
                    self.assertEqual(stats["decisions"], int(interrupted) + waits)
                    self.assertEqual(stats["wait_flat"], waits)
                if offset >= 0:
                    self.assertTrue(after["partial"])

    def test_open_fill_at_noon_keeps_previous_window_entry_evidence(self):
        self.start(-110)
        self.answer(-110, "OPEN")
        self.session.close(NOON + 10)
        before, after = window(self.db), window(self.db, preview=True)
        self.assertEqual(before["stats"]["approved"], 1)
        self.assertEqual(before["rounds"], [])
        self.assertEqual(D(before["stats"]["fees_usd"]), 0)
        self.assertEqual(after["stats"]["decisions"], 0)
        self.assertEqual(D(after["stats"]["fees_usd"]), ENTRY_FEE)
        (row,) = after["rounds"]
        self.assertEqual(row["opened_ms"], NOON)
        self.assertFalse(row["cross_window"])
        self.assertEqual(row["entry_why"], "验证执行")
        self.assertEqual(row["style_hash"], before["style_hash"])

    def test_future_profit_cannot_change_previous_window_or_duplicate_pnl(self):
        self.start(-1000)
        self.answer(-1000, "OPEN")
        self.feed(0, 48300)
        before = window(self.db)
        morning = before["stats"]
        self.assertEqual((morning["closed"], morning["wins"], morning["losses"]), (0, 0, 0))
        self.assertEqual(D(morning["net_closed_usd"]), 0)
        self.assertEqual(D(morning["open_qty_btc"]), QTY)
        self.assertEqual(D(morning["fees_usd"]), ENTRY_FEE)
        self.assertEqual(D(morning["equity_change_usd"]), -QTY - ENTRY_FEE)
        self.assertEqual(D(before["rounds"][0]["mfe_usd"]), 0)
        self.assertIsNone(before["rounds"][0]["closed_ms"])
        self.answer(0, "CLOSE", held=True)
        self.session.close(NOON + 120)
        cursor = self.db.last_batch
        self.assertEqual(window(self.db, end_ms=NOON), before)
        after = window(self.db, preview=True)
        self.assertEqual(self.db.last_batch, cursor)
        self.assertTrue(self.db.verify())
        evening = after["stats"]
        self.assertEqual((evening["closed"], evening["wins"], evening["losses"]), (1, 1, 0))
        exit_fee = QTY * 48299 * RATE
        net = QTY * (48299 - 48001) - ENTRY_FEE - exit_fee
        self.assertEqual(D(evening["fees_usd"]), exit_fee)
        self.assertEqual(D(evening["net_closed_usd"]), net)
        self.assertEqual(D(morning["equity_change_usd"]) + D(evening["equity_change_usd"]), net)
        (row,) = after["rounds"]
        self.assertTrue(row["cross_window"])
        self.assertEqual(row["exit_reason"], "AI_CLOSE")
        self.assertEqual(D(row["fees_usd"]), ENTRY_FEE + exit_fee)
        self.assertEqual(D(row["net_usd"]), net)
        # A collection gap disqualifies performance comparisons, never settlement facts.
        row["uncertain"] = True
        evening["uncertain"] = 1
        evening["ledger"]["examples"][0]["uncertain"] = True
        facts = json.loads(render(after)["messages"][1]["content"])["stats"]
        self.assertEqual(facts["closed"], 0)
        self.assertIsNone(facts["net_closed_usd"])
        self.assertEqual(D(facts["ledger"]["net_usd"]), net)
        example, = facts["ledger"]["examples"]
        self.assertEqual((D(example["entry_avg"]), D(example["exit_avg"])), (48001, 48299))
        self.assertTrue(example["uncertain"])
        self.assertEqual(D(example["fees_usd"]), ENTRY_FEE + exit_fee)

    def test_late_settlement_does_not_rewrite_the_window_when_funding_was_due(self):
        self.start(-1000)
        self.answer(-1000, "OPEN")
        self.feed(0, 48300)
        morning = window(self.db)
        self.answer(0, "WAIT", held=True)
        # The debit was due before noon but received after noon.
        for item in stream(settlement(NOON - T + 200, NOON - T - 500)):
            self.session.add(item)
        self.session.close(NOON + 250)
        self.assertEqual(window(self.db), morning)
        self.assertEqual(D(morning["stats"]["funding_usd"]), 0)
        after = window(self.db, preview=True)
        self.assertEqual(after["stats"]["wait_held"], 1)
        self.assertEqual(after["stats"]["wait_flat"], 0)
        self.assertEqual(D(after["stats"]["funding_usd"]), D("-0.048"))
        self.assertEqual(D(after["stats"]["equity_change_usd"]), D("2.952"))
        self.assertEqual(D(after["rounds"][0]["funding_usd"]), D("-0.048"))

    def test_guard_fill_at_noon_books_loss_only_in_new_window(self):
        self.start(-1100)
        self.answer(-1100, "OPEN")
        self.feed(-100, 47400)
        self.session.pulse(NOON + 1)
        self.session.close(NOON + 20)
        before, after = window(self.db), window(self.db, preview=True)
        self.assertEqual(before["stats"]["closed"], 0)
        self.assertIsNone(before["rounds"][0]["exit_reason"])
        self.assertEqual(after["stats"]["losses"], 1)
        self.assertEqual(after["stats"]["wins"], 0)
        self.assertEqual(after["rounds"][0]["closed_ms"], NOON)
        self.assertEqual(after["rounds"][0]["exit_reason"], "STOP")
        self.assertEqual(D(after["stats"]["net_closed_usd"]), D("-6.4493"))

    def test_stale_end_mark_preserves_fees_without_fabricating_equity(self):
        self.start(-5000)
        self.answer(-5000, "OPEN")
        self.session.close(NOON + 100)
        before = window(self.db)
        self.assertIsNone(before["stats"]["equity_change_usd"])
        self.assertIsNone(before["stats"]["max_drawdown_pct"])
        self.assertIsNone(before["rounds"][0]["net_usd"])
        self.assertEqual(D(before["stats"]["fees_usd"]), ENTRY_FEE)

    def test_rejected_decision_splits_otherwise_identical_flat_waits(self):
        self.start(0)
        self.answer(0, "WAIT", next_min=3)
        self.feed(180010)
        self.answer(180010, "WAIT", next_min=3)
        self.feed(360020)
        self.answer(360020, "OPEN", qty="0")
        recovery = self.session.alarm[0] - NOON
        self.feed(recovery)
        self.answer(recovery, "WAIT", next_min=3)
        self.session.close(NOON + recovery + 120)
        report = window(self.db, preview=True)
        stats = report["stats"]
        self.assertEqual(report["rounds"], [])
        self.assertEqual((stats["decisions"], stats["accepted"], stats["approved"]), (4, 3, 0))
        self.assertEqual((stats["wait_flat"], stats["wait_held"]), (3, 0))
        self.assertEqual(stats["rejected"], {"MUST_BE_POSITIVE": 1})
        self.assertEqual(stats["style_observations"], 3)
        self.assertEqual([w["count"] for w in report["waits"]], [2, 1])
        self.assertEqual(report["waits"][0]["last_ms"], NOON + 180020)
        self.assertEqual(report["waits"][1]["first_ms"], NOON + recovery + 10)
