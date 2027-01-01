"""Offline comparisons using the real reducer, no fee-free synthetic PnL."""

from decimal import Decimal as D, localcontext
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from fly.baseline.metrics import DAY, summarize
from fly.model import Event
from fly.replay import replay
from fly.store import Store
from fly.strategies import payload
from tests.support import events
from tests.test_mandate import T, admitted, push, tick_trade
from tests.market.test_paper import book


class MetricsTests(TestCase):
    def ledger(self, at=T, scale=1, **overrides):
        db = self.enterContext(Store(Path(self.enterContext(TemporaryDirectory())) / "paper.sqlite"))
        config = dict(payload("aggressive"), initial_cash=str(5000 * scale)) | overrides
        db.apply_once(Event("init", 1, at, "Init", config))
        return db

    def fill(self, db, px, *, opening):
        push(db, "Mark", dict(mark=str(px)))
        push(db, "Book", book(db.state.seq, str(px - 1), str(px + 1))[2])
        s = db.state
        scale = s.account.initial_cash / 5000
        command = dict(
            command_id=f"c{s.seq}", decision_id=f"d{s.seq}", snapshot_id=f"s{s.seq}",
            account_version=s.version, config_version=s.config_version, valid_until_ms=s.now + 1000,
            qty=str(D("0.02") * scale), execution="IOC", action="OPEN" if opening else "CLOSE",
            limit_px=str(px + 1 if opening else px - 1),
        )
        if opening:
            command.update(direction="LONG", plan=dict(allow_adverse_add=False, max_added_qty="0",
                                                       risk_usd=str(50 * scale), stop_mark_px="48500"))
        records = push(db, "Command", command)
        self.assertIn("APPROVED", [r["kind"] for r in records], records)
        push(db, delta=100)
        self.assertEqual(bool(db.state.account.qty), opening)

    def test_complete_rounds_use_per_round_start_and_net_after_fees(self):
        db = self.ledger()
        for exit_px in (50500, 49700):
            self.fill(db, 50000, opening=True)
            self.fill(db, exit_px, opening=False)
        result = summarize(db, start_ms=T, end_ms=db.state.now + 1)
        self.assertEqual((result["fills"], result["closed"], result["comparable"]), (4, 2, 2))
        self.assertEqual((result["wins"], result["losses"]), (1, 1))
        self.assertEqual((result["gains_usd"], result["lost_usd"]), ("9.0555", "6.9373"))
        mean = 50 * (D("9.0555") / 5000 - D("6.9373") / D("5009.0555"))
        self.assertEqual(D(result["mean_return_pct"]), round(mean, 6))
        self.assertEqual(D(result["pf"]), round(D("9.0555") / D("6.9373"), 6))
        self.assertEqual((result["fees_usd"], result["equity_change_usd"]), ("1.8018", "2.1182"))
        with localcontext() as ctx:
            ctx.prec = 6
            self.assertEqual(result, summarize(db, start_ms=T, end_ms=db.state.now + 1))
        self.assertEqual(json.loads(json.dumps(result, allow_nan=False)), result)
        self.assertTrue(db.verify())

    def test_compact_plan_includes_open_drawdown_and_excludes_carried_close(self):
        db, cmd = admitted(self, compact=True)
        push(db, "Command", cmd)
        push(db, delta=1400)
        push(db, "Mark", dict(mark="49100"))
        start = db.state.now + 1
        push(db, "Mark", dict(mark="50299"))
        push(db, "Book", book(1499, "50298", "50300")[2])
        cut = db.state.now + 1
        tick_trade(db, "50301")
        push(db, delta=310)
        held = summarize(db, start_ms=T, end_ms=cut)
        self.assertEqual((held["unclosed"], held["closed"], held["pf"]), (1, 0, None))
        self.assertEqual(held["max_drawdown_pct"], "0.33782")
        self.assertEqual(held["end_equity_usd"], "5031.069")
        carried = summarize(db, start_ms=start, end_ms=db.state.now + 1)
        self.assertEqual((carried["closed"], carried["cross_window"], carried["comparable"]), (1, 1, 0))
        self.assertEqual(carried["start_equity_usd"], "4983.109")
        self.assertEqual(carried["fees_usd"], "0.3018")
        self.assertIsNone(carried["mean_return_pct"])
        finished = summarize(db, start_ms=T, end_ms=db.state.now + 1)
        self.assertEqual((finished["pf_reason"], finished["pf"]), ("NO_LOSSES", None))
        self.assertEqual(finished["mean_return_pct"], "0.616144")

    def test_late_settlement_corrects_profit_only_at_receipt(self):
        db = self.ledger(T - 500)
        self.fill(db, 50000, opening=True)
        push(db, delta=500)
        self.fill(db, 50500, opening=False)
        cut = db.state.now + 1
        push(db, "FundingSettled", dict(settlement_ms=T, oracle_px="50000", rate="0.0001"))
        before = summarize(db, start_ms=T - 500, end_ms=cut)
        after = summarize(db, start_ms=T - 500, end_ms=cut + 1)
        self.assertEqual((before["closed"], before["comparable"], before["missing_funding"]), (1, 0, 1))
        self.assertEqual((after["closed"], after["comparable"], after["missing_funding"]), (1, 1, 0))
        self.assertEqual((before["funding_usd"], after["funding_usd"]), ("0", "-0.1"))
        self.assertEqual(after["gains_usd"], "8.9555")

    def test_gap_retains_closed_round_and_cash_without_pf(self):
        with TemporaryDirectory() as root, Store(Path(root) / "paper.sqlite") as db:
            source = events()
            state = replay(db, source)
            report = summarize(db, start_ms=source[0].recv_ms, end_ms=state.now + 1)
            self.assertEqual((report["uncertain"], report["closed"], report["comparable"]), (1, 1, 0))
            self.assertEqual((report["end_equity_usd"], report["fees_usd"]), ("4992.882", "1.908"))
            self.assertEqual(report["pf_reason"], "NO_COMPARABLE_ROUNDS")
            self.assertTrue(report["incomplete"])

    def test_stale_mark_cannot_value_an_unclosed_position(self):
        db = self.ledger()
        self.fill(db, 50000, opening=True)
        result = summarize(db, start_ms=T, end_ms=db.state.now + 5000)
        self.assertIsNone(result["end_equity_usd"])
        self.assertIsNone(result["return_pct"])
        self.assertIsNone(result["max_drawdown_pct"])
        self.assertTrue(result["incomplete"])

    def test_full_utc_days_and_account_scale(self):
        midnight = T // DAY * DAY
        reports = []
        for scale in (1, 10):
            # A daily synthetic feed has a different expiry than the live book.
            db = self.ledger(midnight - 1000, scale, stale_ms=31 * DAY)
            for day in range(30):
                at = midnight + day * DAY
                push(db, "Mark", dict(mark="50000"), delta=at - db.state.now)
                if day in (4, 27):
                    self.fill(db, 50000, opening=True)
                    self.fill(db, 50500 if day == 4 else 49700, opening=False)
            end = midnight + 30 * DAY
            push(db, delta=end - 1 - db.state.now)
            report = summarize(db, start_ms=midnight, end_ms=end)
            self.assertEqual((report["effective_days"], report["zero_trade_days"]), (30, 28))
            self.assertEqual(report["period_returns_pct"], {"7d": "-0.139", "30d": "0.042"})
            self.assertEqual(report["period_goals_pct"], {"7d": "20", "30d": "60"})
            reports.append(report)
        for key in ("pf", "return_pct", "mean_return_pct", "max_drawdown_pct", "period_returns_pct"):
            self.assertEqual(reports[0][key], reports[1][key], key)
        self.assertEqual(D(reports[0]["equity_change_usd"]) * 10, D(reports[1]["equity_change_usd"]))

    def test_zero_trade_idle_window_missing_a_day_has_no_period_result(self):
        start = T // DAY * DAY
        db = self.ledger(start - 1, stale_ms=8 * DAY)
        for day in (0, 1, 2, 4, 5, 6):
            push(db, "Mark", dict(mark="50000"), delta=start + day * DAY - db.state.now)
        report = summarize(db, start_ms=start, end_ms=start + 7 * DAY)
        self.assertEqual((report["effective_days"], report["zero_trade_days"]), (6, 6))
        self.assertFalse(report["period_returns_pct"])
        self.assertTrue(report["incomplete"])
        self.assertIsNone(report["pf"])
        self.assertIsNone(report["mean_return_pct"])

    def test_flat_and_loss_only_denominators(self):
        for exit_px, expected in ((50002, None), (49900, "0")):
            db = self.ledger(taker_rate="0", maker_rate="0")
            self.fill(db, 50000, opening=True)
            self.fill(db, exit_px, opening=False)
            result = summarize(db, start_ms=T, end_ms=db.state.now + 1)
            self.assertEqual(result["pf"], expected)
            self.assertEqual(result["flat"], int(exit_px == 50002))
            self.assertIsNotNone(result["mean_return_pct"])
