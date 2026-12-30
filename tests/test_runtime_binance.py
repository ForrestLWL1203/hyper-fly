"""Reference shocks can request attention, never fill an order or replace HL."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fly.decision.session import export
from fly.runtime.session import LiveSession
from fly.store import Store
from tests.market.test_binance_signal import quote
from tests.market.test_core import book, gap, trade
from tests.market.test_paper import SCRIPT, T, mark, stream
from tests.test_runtime_session import Controlled


class BinanceRuntimeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(Store(self.root / "paper.sqlite", compact=True))
        self.worker = Controlled(self.db)
        payload = json.loads(SCRIPT.read_text().splitlines()[0])["payload"] | {"execution_version": 2}
        self.actor = LiveSession(self.db, self.worker, start_ms=T, payload=payload)

    def feed(self, *items):
        for row in stream(*items):
            self.actor.add(row)

    def pulse(self, at):
        self.actor.pulse(T + at)

    def warm(self, answer=True):
        self.feed(mark(0), book(0, 48000), quote(0, 48000))
        self.pulse(1)
        if answer:
            self.worker.answer(next_min=15)
            self.pulse(2)
            self.pulse(3)
        for t in range(1000, 10000, 1000):
            self.feed(mark(t), book(t, 48000), quote(t, 48000))
        self.pulse(9999)
        self.assertEqual(len(self.worker.requests), 1)

    def finish(self, at):
        self.actor.close(T + at)
        self.assertTrue(self.db.verify())
        export(self.db, self.root, trader="proactive")
        return json.loads((self.root / "decisions.json").read_text())

    def test_selloff_before_hl_breaks_sleep_once_and_samples_never_wake(self):
        self.warm()
        self.feed(quote(10000, 47700, thin="bids", delay=5))
        self.pulse(10001)
        self.assertEqual(len(self.worker.requests), 2)
        message = self.worker.requests[-1]["messages"][-1]["content"]
        self.assertIn("中价急变-62.5bp", message)
        self.assertIn("买侧前5档金额10s降", message)
        self.assertIn("47999/48001", message)
        self.worker.answer()
        self.pulse(10005)
        # HL reaches the same threshold afterwards by receipt, but its packet
        # actually carries the earlier exchange time. Do not infer causality.
        self.feed(book(10100, 47700, delay=150))
        for t in range(11000, 71000, 1000):
            self.feed(mark(t, "47700"), book(t, 47700), quote(t, 47700, thin="bids"))
        review = self.finish(71001)
        self.assertFalse(self.db.state.orders)
        self.assertEqual([w["reasons"] for w in review["wakeups"]], [["STARTUP"], ["binance_shock"]])
        wake = review["wakeups"][1]
        self.assertTrue(wake["urgent"])
        self.assertEqual(wake["observations"][0]["evidence"], "depth")
        report = review["lead_lag"]
        self.assertEqual(
            (report["starts"], report["full_window_pairs"], report["opposite_order"]), (1, 1, 1)
        )
        self.assertEqual(report["by_receipt"]["binance_first"]["median_lead_ms"], "100")
        self.assertEqual(report["by_exchange"]["hl_first"]["mean_lead_ms"], "45.00")
        self.assertEqual(report["unobserved_horizons"], 0)
        self.assertEqual(report["early_requests"][0]["snapshot_lead_ms"], 100)
        self.assertTrue(report["early_requests"][0]["accepted_before_hl"])
        samples = [r for r in report["records"] if r["kind"] == "sample"]
        self.assertEqual([r["horizon_ms"] for r in samples], [5000, 15000, 60000])
        self.assertTrue(all("hl" in r and "binance" in r for r in samples))

    def test_price_without_confirmation_is_measured_but_does_not_interrupt(self):
        self.warm()
        self.feed(quote(10000, 47700), gap(10100, "book", venue="binance"))
        review = self.finish(10110)
        self.assertEqual(len(review["wakeups"]), 1)
        self.assertEqual([r["kind"] for r in review["lead_lag"]["records"]], ["start", "gap"])
        self.assertEqual(review["lead_lag"]["unobserved_horizons"], 3)

    def test_delayed_trade_confirmation_shortens_the_time_actually_available(self):
        self.feed(mark(0), book(0, 48000), trade(0, qty="0.5", venue="binance"))
        self.pulse(1)
        self.worker.answer(next_min=15)
        self.pulse(500)
        self.pulse(501)
        for t in range(1000, 900000, 1000):
            if t >= 890000:
                self.feed(mark(t), book(t, 48000), quote(t, 48000))
            self.feed(trade(t, qty="0.5", venue="binance"))
        self.feed(quote(900000, 47700))
        self.pulse(900001)
        self.assertEqual(len(self.worker.requests), 1)
        self.feed(trade(900100, "SELL", "400", venue="binance"))
        self.pulse(900101)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertIn("主卖", self.worker.requests[-1]["messages"][-1]["content"])
        self.worker.answer()
        self.pulse(900110)
        self.feed(book(900300, 47700))
        review = self.finish(900400)
        self.assertEqual(review["wakeups"][-1]["observations"][0]["evidence"], "flow")
        report = review["lead_lag"]
        self.assertEqual(report["by_receipt"]["binance_first"]["median_lead_ms"], "300")
        self.assertEqual(report["early_requests"][0]["snapshot_lead_ms"], 200)
        self.assertEqual(report["unobserved_horizons"], 3)

    def test_same_millisecond_shock_invalidates_old_open_before_admission(self):
        self.warm(answer=False)
        self.worker.answer("OPEN", ttl_ms=20000)
        self.feed(quote(10000, 47700, thin="bids"))
        self.pulse(10001)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertIn("中价急变", self.worker.requests[-1]["messages"][-1]["content"])
        self.worker.answer()
        self.pulse(10012)
        review = self.finish(10150)
        self.assertEqual(review["decisions"][0]["reason"], "STALE_REQUEST")
        self.assertFalse(self.db.state.orders)

    def test_first_hl_move_is_not_merged_away_while_alert_reply_is_pending(self):
        self.warm()
        self.feed(quote(10000, 47700, thin="bids"))
        self.pulse(10001)
        self.worker.answer("OPEN")
        self.feed(book(10100, 47700))
        self.pulse(10101)
        self.assertEqual(len(self.worker.requests), 3)
        self.assertIn("47699/47701", self.worker.requests[-1]["messages"][-1]["content"])
        review = self.finish(10250)
        self.assertEqual(review["decisions"][1]["reason"], "STALE_REQUEST")
        self.assertFalse(review["lead_lag"]["early_requests"][0]["accepted_before_hl"])
        self.assertFalse(self.db.state.orders)

    def test_late_alert_survives_loss_of_reference_while_worker_drains(self):
        self.warm(answer=False)
        self.feed(quote(10000, 47700, thin="bids"), gap(10020, "all", venue="binance"))
        self.pulse(10030)
        self.assertEqual(len(self.worker.requests), 1)
        self.worker.answer("OPEN")
        self.pulse(10040)
        self.pulse(10041)
        message = self.worker.requests[-1]["messages"][-1]["content"]
        self.assertIn("未确认历史", message)
        self.assertIn("中价急变", message)
        self.assertIn("Binance盘口断流", message)
        self.assertFalse(self.db.state.orders)
        self.finish(10150)

    def test_missing_hl_defers_shock_until_fresh_executable_book(self):
        self.warm()
        self.feed(gap(9999, "book"), quote(10000, 47700, thin="bids"))
        self.pulse(10001)
        self.assertEqual(len(self.worker.requests), 1)
        self.feed(gap(10010, "book", False), book(10020, 48000))
        self.pulse(10021)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertIn("中价急变", self.worker.requests[-1]["messages"][-1]["content"])
        self.finish(10040)

    def test_reference_analyzer_fault_does_not_block_hl_or_independent_stop(self):
        self.warm(answer=False)
        with (
            patch.object(self.actor.feed.signal, "observe", side_effect=RuntimeError()),
            patch.object(self.actor.feed.leadlag, "observe", side_effect=ArithmeticError()),
        ):
            self.feed(quote(10000, 47700, thin="bids"))
        self.worker.answer("OPEN", ttl_ms=20000)
        self.pulse(10010)
        self.pulse(10120)
        self.assertTrue(self.db.state.account.qty)
        self.feed(mark(10200, "47300"), book(10200, 47300))
        self.pulse(10500)
        self.assertFalse(self.db.state.account.qty)
        self.assertEqual([str(f["px"]) for f in self.db.state.fills], ["48001", "47299"])
        self.finish(10510)
