"""Offline performance accounting through real paper dispatch, recovery and retention."""

from decimal import Decimal
import unittest
from unittest.mock import patch

from fly.runtime import closed_archive, log_archive, status
from fly.runtime.audit import audit
from fly.runtime.session import LiveSession
from fly.store import Store
from tests import test_review_runtime as fixture, test_runtime_session as runtime
from tests.market.test_paper import T, book, gap, mark
from tests.test_review_window import HOUR, NOON
from tests.test_runtime_session import Controlled


class PerformanceLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.a = fixture.LoopTests()
        self.addCleanup(self.a.doCleanups)
        self.a.setUp()

    def report(self):
        return audit(self.a.root, db=self.a.root / "costs.sqlite")["performance"]

    def test_try_and_revert_split_actual_dispatches_but_group_same_version(self):
        a = self.a
        a.first()
        a.decide(0)
        a.cut(500)
        a.decide(500)
        a.poll(700)
        a.answer.update(action="REVERT", guidance=None)
        second = 12 * HOUR
        a.cut(second)
        a.poll(second + 4)
        a.decide(second)
        a.cut(second + 500)
        a.decide(second + 500)

        original, trial = (a.worker.requests[i]["style_hash"] for i in (0, 2))
        self.assertNotEqual(original, trial)
        report = self.report()
        self.assertEqual([p["style_hash"] for p in report["periods"]], [original, trial, original])
        self.assertEqual(report["periods"][1]["start_ms"], NOON + 500)
        self.assertEqual(report["periods"][2]["start_ms"], NOON + second + 500)
        self.assertCountEqual([v["style_hash"] for v in report["versions"]], [original, trial])

    def test_flat_wait_tracks_btc_without_fabricating_trades(self):
        a = self.a
        a.feed(-1000, 48000)
        a.decide(-1000)
        a.cut(-500, 48480)
        a.decide(-500)
        report = self.report()
        (period,) = report["periods"]
        self.assertEqual(Decimal(period["btc_return_pct"]), 1)
        self.assertEqual(Decimal(period["account_return_pct"]), 0)
        self.assertEqual(Decimal(period["difference_pp"]), -1)
        self.assertEqual(Decimal(period["observed_max_drawdown_pct"]), 0)
        self.assertEqual(report["versions"][0]["closed"]["rounds"], 0)

    def test_stop_attributed_once_after_restart_and_archives(self):
        a = self.a
        a.feed(-1000)
        a.decide(-1000, "OPEN")
        original = a.worker.requests[0]["style_hash"]
        a.feed(-870, 47400)
        a.actor.pulse(NOON - 750)
        a.actor.close(NOON - 700)
        (stopped,) = a.db.state.rounds
        self.assertEqual(stopped["reason"], "STOP")
        a.db.close()
        a.db = a.enterContext(Store(a.root / "paper.sqlite", compact=True))
        a.worker = Controlled(a.db)
        a.actor = LiveSession(
            a.db, a.worker, start_ms=NOON, payload=a.payload, resume=True,
            binding=dict(budget_id=a.costs.identity),
        )
        a.feed(0, 47400)
        a.decide(0)
        end = 31 * 24 * HOUR
        a.cut(end)
        a.decide(end)

        before = self.report()
        self.assertEqual(before["rounds"][stopped["plan_id"]]["entry"]["style_hash"], original)
        self.assertGreater(Decimal(before["periods"][0]["observed_max_drawdown_pct"]), 0)
        (version,) = before["versions"]
        closed = version["closed"]
        self.assertEqual((closed["rounds"], closed["wins"]), (1, 0))
        self.assertEqual(Decimal(closed["net_usd"]), stopped["net"])
        self.assertEqual(Decimal(closed["fees_usd"]), a.db.state.account.fees)
        options = dict(session=a.actor.recorder.session, now_ms=a.actor.state.now)
        self.assertEqual(closed_archive.maintain(a.root, **options), 1)
        self.assertGreater(log_archive.maintain(a.root, **options), 0)
        self.assertEqual(self.report(), before)


class ModelPerformanceTests(unittest.TestCase):
    def setUp(self):
        self.case = case = runtime.RuntimeTests()
        self.addCleanup(case.doCleanups)
        case.setUp()
        case.start(binding=dict(model_name="A", thinking="low"))
        case.warm()

    def test_handover_during_position_is_not_a_win_or_loss_for_either_model(self):
        case = self.case
        case.worker.answer("OPEN")
        case.pulse(10)
        case.pulse(111)
        other = Controlled(case.db)
        case.a.handover(
            other, model="mock", binding=dict(model_name="B", thinking="high"),
            revision=1, timeout_ms=10000, now=T + 125,
        )
        case.pulse(126)
        other.answer("CLOSE", held=True)
        case.pulse(160)
        case.pulse(280)
        case.a.close(T + 300)
        data = audit(case.root)["performance"]
        (row,) = data["rounds"].values()
        self.assertEqual(row["entry"]["model"], "A")
        self.assertEqual([(p["model"], p["thinking"]) for p in row["participants"]],
                         [("A", "low"), ("B", "high")])
        self.assertEqual(row["excluded"], "mixed")
        self.assertEqual([v["closed"]["rounds"] for v in data["models"]], [0, 0])
        self.assertEqual(Decimal(data["excluded"]["mixed"]["net_usd"]), case.db.state.rounds[0]["net"])
        first, second = data["periods"]
        self.assertEqual(first["end_ms"], second["start_ms"])
        self.assertEqual(first["end_equity_usd"], second["start_equity_usd"])

    def test_idle_pause_omits_market_move_and_stale_mark_has_no_benchmark(self):
        case = self.case
        case.worker.answer()
        case.pulse(10)
        case.a.control("pause", T + 20)
        case.pulse(21)
        self.assertIsNone(case.a.performance)
        case.feed(mark(50, "48600"), book(50, "48599", "48601"))
        case.a.control("resume", T + 151)
        case.pulse(152)
        case.feed(gap(160, "context"))
        case.pulse(161)
        first, second = audit(case.root)["performance"]["periods"]
        self.assertEqual(first["end_ms"], T + 20)
        self.assertEqual(second["start_mark"], "48600")
        self.assertIsNone(second["btc_return_pct"])
        self.assertIsNone(second["difference_pp"])
        self.assertTrue(second["interrupted"])
        self.assertEqual(status.snapshot(case.a, T + 161)["performance"], second)

    def test_observer_fault_does_not_block_automatic_stop(self):
        case = self.case
        case.worker.answer("OPEN")
        case.pulse(10)
        case.pulse(111)
        with patch("fly.runtime.performance.observe", side_effect=ValueError("TEST")):
            case.feed(book(130, "47399", "47401"), mark(130, "47400"))
            case.pulse(240)
        self.assertEqual(case.db.state.rounds[0]["reason"], "STOP")
        self.assertTrue(case.db.verify())
