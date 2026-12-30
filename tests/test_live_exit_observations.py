"""Exercise live exit measurements through the paper actor and its committed log."""

from decimal import Decimal as D
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fly.review.brief import window
from fly.review.prompt import render
from fly.runtime.session import LiveSession
from fly.store import Store
from tests.market.test_paper import SCRIPT, T, book, gap, mark, stream
from tests.test_runtime_session import Controlled


MINUTE = 60_000
FEE = D("0.00045")


class LiveExitTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "paper.sqlite"
        self.payload = json.loads(SCRIPT.read_text().splitlines()[0])["payload"] | {
            "execution_version": 2
        }
        self.start(0)

    def start(self, at):
        self.db = self.enterContext(Store(self.path, compact=True))
        self.worker = Controlled(self.db)
        self.session = LiveSession(
            self.db, self.worker, start_ms=T + at, payload=self.payload, resume=bool(at)
        )

    def quote(self, at, price):
        for row in stream(mark(at, str(price)), book(at, str(price - 1), str(price + 1))):
            self.session.add(row)
        self.session.pulse(T + at + 1)

    def exit(self, action="CLOSE", *, minutes=720, arrival_qty=None, **fields):
        self.quote(0, 48000)
        self.worker.answer("OPEN", basis_tf="4h", horizon_min=minutes, why="四小时突破")
        self.session.pulse(T + 10)
        self.session.pulse(T + 111)
        self.assertEqual(self.db.state.plan.started_ms, T + 110)
        self.quote(150, 48300)
        self.worker.answer(action, held=True, why="十五分钟承接减弱", next_min=15, **fields)
        self.session.pulse(T + 160)
        if arrival_qty is not None:
            # A shrinking bid during order latency can only fill part of the IOC.
            self.session.add(next(stream(book(230, "48299", "48301", buy_qty=arrival_qty))))
        self.session.pulse(T + 261)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertFalse(self.worker.busy)
        return self.db.state

    def observations(self):
        return [item for _, log in self.db.decision_log() for item in log.get("exit_observations", ())]

    def assert_unchanged(self, initial):
        actual = self.db.state
        self.assertEqual(actual.account, initial.account)
        self.assertEqual(actual.fills, initial.fills)
        self.assertEqual(actual.rounds, initial.rounds)
        self.assertTrue(self.db.verify())

    def test_close_keeps_observing_after_flat_without_trading_or_an_extra_wake(self):
        flat = self.exit()
        self.assertEqual(flat.account.qty, 0)
        opened, closed = flat.fills
        self.assertEqual((opened["time_ms"], closed["time_ms"]), (T + 110, T + 260))
        (pending,) = self.db.decision_checkpoint()["runtime"]["exit_pending"]
        self.assertEqual(
            pending["targets"],
            {"15m": T + 900260, "1h": T + 3600260, "plan": T + 110 + 720 * MINUTE},
        )
        # Keep quotes fresh with ordinary policy. Flat-account thinning omits
        # these ticks from the ledger, but the observation still needs them.
        for at in range(3100, 900100, 3000):
            self.quote(at, 48200)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertFalse(self.observations())
        # next_min is relative to the answer. The measurement is relative to the fill.
        self.session.pulse(T + 900161)
        self.assertEqual(len(self.worker.requests), 3)
        self.assertFalse(self.worker.requests[-1]["held"])
        self.worker.answer(next_min=15)
        self.session.pulse(T + 900170)
        self.session.pulse(T + 900171)
        self.assertNotIn("exit_horizons", window(self.db, preview=True)["stats"])
        self.quote(900260, 48195)
        (confirmed,) = self.observations()
        self.assertEqual(confirmed["resolved_ms"], T + 900260)
        self.assertEqual(len(self.worker.requests), 3)
        self.quote(900262, 48250)  # A later, better bid must not change the measured exit.
        self.session.close(T + 900265)

        (point,) = self.observations()
        self.assertEqual(point, confirmed)
        self.assertEqual(point["horizon"], "15m")
        self.assertEqual(point["due_ms"], T + 900260)
        self.assertEqual(point["fill_id"], closed["fill_id"])
        self.assertEqual((point["basis_tf"], point["horizon_min"]), ("4h", 720))
        self.assertIsNone(point["reason"])
        actual = D(point["actual_usd"])
        self.assertEqual(actual, flat.rounds[0]["net"])
        diff = D("0.01") * (48299 - 48194) * (1 - FEE)
        self.assertEqual(D(point["delta_usd"]), diff)
        self.assertEqual(D(point["hold_usd"]), actual - diff)
        self.assertEqual(D(point["adverse_usd"]), D("1.04"))
        report = window(self.db, preview=True)
        self.assertEqual(report["stats"]["closed"], 1)
        self.assertEqual(report["stats"]["exit_horizons"]["by_horizon"]["15m"]["better"], 1)
        (case,) = json.loads(render(report)["messages"][1]["content"])["exit_cases"]
        self.assertEqual(case["opening_why"], "四小时突破")
        self.assertEqual(case["why"], "十五分钟承接减弱")
        self.assertEqual(D(case["after"]["15m"]["delta_usd"]), diff)
        self.assertEqual(len(self.worker.requests), 3)
        self.assert_unchanged(flat)

    def test_reduce_only_values_the_exited_size_at_the_original_plan_time(self):
        reduced = self.exit("REDUCE", minutes=1, qty="0.008", arrival_qty="0.004")
        order = reduced.orders[reduced.fills[-1]["order_id"]]
        self.assertEqual((order.qty, order.filled), (D("0.008"), D("0.004")))
        self.assertEqual(reduced.account.qty, D("0.006"))
        for at in range(3100, 60000, 3000):
            self.quote(at, 48400)
        self.assertFalse(self.observations())
        self.quote(60110, 48400)
        self.session.close(T + 60111)
        (point,) = self.observations()
        self.assertEqual((point["action"], point["horizon"]), ("REDUCE", "plan"))
        self.assertEqual(point["due_ms"], point["opened_ms"] + MINUTE)
        self.assertEqual(D(point["qty_btc"]), D("0.004"))
        self.assertEqual(D(point["delta_usd"]), D("0.004") * (48299 - 48399) * (1 - FEE))
        report = window(self.db, preview=True)
        self.assertEqual(report["stats"]["closed"], 0)
        self.assertEqual(report["stats"]["exit_horizons"]["by_horizon"]["plan"]["worse"], 1)
        self.assertEqual(len(self.worker.requests), 2)
        self.assert_unchanged(reduced)

    def test_restart_records_each_interrupted_horizon_once_and_no_synthetic_profit(self):
        flat = self.exit()
        self.session.close(T + 500)
        for at in (600, 800):
            self.db.close()
            self.start(at)
            self.session.close(T + at + 100)
            self.assertFalse(self.worker.requests)
            self.assertNotIn("exit_pending", self.db.decision_checkpoint()["runtime"])
        points = self.observations()
        self.assertCountEqual([r["horizon"] for r in points], ["15m", "1h", "plan"])
        for point in points:
            self.assertEqual(point["resolved_ms"], T + 600)
            self.assertEqual(point["reason"], "OBSERVATION_INTERRUPTED")
            self.assertIsNone(point["delta_usd"])
        report = window(self.db, preview=True)
        summary = report["stats"]["exit_horizons"]
        self.assertEqual(summary["matched_fills"], 0)
        self.assertEqual(summary["unavailable_reasons"], {"OBSERVATION_INTERRUPTED": 3})
        self.assertNotIn("exit_cases", report)
        self.assert_unchanged(flat)

    def test_gap_while_flat_marks_observations_unavailable(self):
        flat = self.exit()
        self.session.add(next(stream(gap(300, "book"))))
        self.session.close(T + 400)
        points = self.observations()
        self.assertEqual(len(points), 3)
        self.assertTrue(all(p["reason"] == "DATA_GAP" and p["hold_usd"] is None for p in points))
        self.assert_unchanged(flat)

    def test_unfilled_exit_never_starts_a_measurement(self):
        held = self.exit(limit_px="48400")
        self.assertEqual(len(held.fills), 1)
        self.session.close(T + 500)
        self.assertNotIn("exit_pending", self.db.decision_checkpoint()["runtime"])
        self.assertFalse(self.observations())
        self.assertNotIn("exit_horizons", window(self.db, preview=True)["stats"])
        self.assert_unchanged(held)
