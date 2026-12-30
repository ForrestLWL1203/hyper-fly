"""Crash windows, outage treatment and model changes at the real decision boundary."""

from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from fly.decision.session import export
from fly.runtime.session import LiveSession
from fly.store import Store
from tests.market.test_paper import SCRIPT, T, book, mark, stream, trade
from tests.test_runtime_session import Controlled


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.file = self.root / "paper.sqlite"
        self.payload = json.loads(SCRIPT.read_text().splitlines()[0])["payload"] | dict(
            execution_version=2
        )
        self.start()

    def start(self, at=0, **options):
        self.store = Store(self.file, compact=True)
        self.addCleanup(self.store.close)
        self.worker = Controlled(self.store)
        self.a = LiveSession(
            self.store, self.worker, start_ms=T + at, payload=self.payload, resume=at > 0, **options
        )

    def feed(self, *items):
        for row in stream(*items):
            self.a.add(row)

    def warm(self, t=0):
        self.feed(mark(t), book(t))
        self.a.pulse(T + t + 1)

    def report(self, at):
        self.a.close(T + at)
        self.assertTrue(self.store.verify())
        export(self.store, self.root, trader="proactive")
        return json.loads((self.root / "decisions.json").read_text())

    def entries(self, key):
        return [row[key] for _, row in self.store.decision_log() if key in row]

    def opened(self):
        self.warm()
        self.worker.answer("OPEN")
        self.a.pulse(T + 10)
        self.a.pulse(T + 111)
        self.assertEqual(self.store.state.account.qty, Decimal("0.01"))

    def test_live_event_loop_sleep_before_arrival_does_not_match_old_quote(self):
        self.a._clock = lambda: T
        self.warm()
        self.worker.answer("OPEN")
        self.a.pulse(T + 10)
        self.a.pulse(T + 11)
        self.assertEqual(len(self.store.state.live()), 1)
        self.a.pulse(T + 400000)
        self.assertFalse(self.store.state.fills)
        self.assertFalse(self.store.state.live())
        self.assertEqual(len(self.worker.requests), 1)
        self.warm(400010)
        self.assertEqual(len(self.worker.requests), 2)
        r = self.report(400100)
        self.assertEqual(r["runtime"]["stalls"], 1)
        self.assertEqual(r["runtime"]["restarts"], 0)
        self.assertEqual(r["transitions"][0]["kind"], "STALL")

    def test_stall_during_model_call_discards_old_reply_before_wakeup(self):
        self.a._clock = lambda: T
        self.warm()
        self.worker.answer("OPEN")
        self.a.pulse(T + 6000)
        self.warm(6100)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertFalse(self.store.state.orders)
        self.assertEqual(self.entries("result")[0]["reason"], "INTERRUPTED")
        self.assertIn("行情处理停顿后恢复", self.worker.requests[-1]["messages"][-1]["content"])
        self.report(6500)

    def test_stall_at_shutdown_never_runs_elapsed_orders_against_old_market(self):
        self.a._clock = lambda: T
        self.warm()
        self.worker.answer("OPEN")
        self.a.pulse(T + 10)
        self.a.pulse(T + 11)
        r = self.report(20000)
        self.assertFalse(self.store.state.fills)
        self.assertEqual(r["runtime"]["stalls"], 1)
        self.assertEqual(r["runtime"]["closing"], True)

    def test_crash_after_snapshot_before_submission_and_second_crash_after_gap(self):
        self.feed(mark(0), book(0))
        with patch.object(self.worker, "submit", side_effect=RuntimeError("interruption")):
            with self.assertRaises(RuntimeError):
                self.a.pulse(T + 1)
        old = self.store.decision_checkpoint()["in_flight"]["command_id"]
        sid = self.a.recorder.session
        self.store.close()
        self.start(100)
        self.assertFalse(self.worker.requests)
        self.assertEqual(self.entries("result")[0]["command_id"], old)
        self.assertEqual(self.a.recorder.previous.batch, 0)
        self.store.close()
        self.start(200)
        self.warm(200)
        self.assertEqual(self.a.recorder.session, sid)
        self.assertEqual(self.a.feed.cursor, 4)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertNotEqual("d-" + self.worker.requests[0]["snapshot_hash"], old)
        handoff = self.worker.requests[0]["messages"][-1]["content"]
        for detail in ("异常中断后恢复", "旧决策已作废", "当前空仓", "勿重发旧指令"):
            self.assertIn(detail, handoff)
        self.worker.answer()
        self.a.pulse(T + 220)
        self.a.pulse(T + 230)
        report = self.report(250)
        self.assertEqual([r["reason"] for r in report["decisions"]], ["INTERRUPTED", None])
        self.assertEqual(report["runtime"]["restarts"], 2)
        self.assertEqual(report["previous"]["market"], 4)
        self.assertFalse(self.store.state.orders)

    def test_restart_carries_position_and_handoff_until_first_accepted_decision(self):
        self.opened()
        self.a.close(T + 140)
        self.store.close()
        self.start(120_140)
        self.assertFalse(self.worker.requests)
        self.warm(120_150)
        body = self.worker.requests[0]["messages"][-1]["content"]
        for detail in ("引擎重启", "120秒", "仍有持仓", "0.01 BTC", "47501", "离线期间不推定成交"):
            self.assertIn(detail, body)
        self.assertIn("handoff", self.store.decision_checkpoint()["runtime"])
        self.worker.answer("WAIT", held=True)
        self.a.pulse(T + 120_160)
        self.a.pulse(T + 120_161)
        self.assertNotIn("handoff", self.store.decision_checkpoint()["runtime"])
        self.a.alarm = (T + 120_180, "RECOVERY")
        self.warm(120_180)
        self.assertEqual(len(self.worker.requests), 2)
        self.assertNotIn("恢复交接", self.worker.requests[-1]["messages"][-1]["content"])
        self.report(120_200)

    def test_undelivered_old_candidate_cannot_fill_on_reconnect(self):
        self.warm()
        self.worker.answer("OPEN")
        self.a.pulse(T + 10)
        self.store.close()
        self.start(20)
        self.warm(20)
        self.a.pulse(T + 140)
        self.assertFalse(self.store.state.orders)
        self.assertEqual(self.entries("result")[0]["reason"], "INTERRUPTED")
        self.assertEqual(self.entries("wake")[-1]["reasons"], ["RECOVERY"])
        self.report(200)

    def test_process_dies_without_cleanup_after_receiving_open(self):
        # Exercise the real file lock and SQLite journal. Only the child exits
        # abruptly, after polling an OPEN but before committing its group.
        self.store.close()
        child = """
import json, os, sys
from fly.runtime.session import LiveSession
from fly.store import Store
from tests.market.test_paper import T, book, mark, stream
from tests.test_runtime_session import Controlled
store = Store(sys.argv[1], compact=True)
worker = Controlled(store)
actor = LiveSession(store, worker, start_ms=T, payload=json.loads(sys.argv[2]))
for item in stream(mark(0), book(0)):
    actor.add(item)
actor.pulse(T + 1)
worker.answer("OPEN")
actor.pulse(T + 10)
print(store.decision_checkpoint()["in_flight"]["command_id"], flush=True)
os._exit(23)
"""
        result = subprocess.run(
            [sys.executable, "-B", "-c", child, str(self.file), json.dumps(self.payload)],
            cwd=Path(__file__).resolve().parents[1],
            text=True,
            capture_output=True,
            timeout=15,
        )
        self.assertEqual(result.returncode, 23, result.stderr)
        old = result.stdout.strip()
        self.start(200)
        self.assertFalse(self.worker.requests)
        self.assertEqual(
            [(r["command_id"], r["reason"]) for r in self.entries("result")], [(old, "INTERRUPTED")]
        )
        self.warm(200)
        self.assertEqual(len(self.worker.requests), 1)
        self.assertNotEqual("d-" + self.worker.requests[0]["snapshot_hash"], old)
        self.worker.answer()
        self.a.pulse(T + 220)
        self.a.pulse(T + 230)
        self.assertFalse(self.store.state.orders)
        self.assertFalse(self.store.state.fills)
        self.assertEqual(len(self.report(300)["decisions"]), 2)

    def test_crash_after_order_approval_before_arrival_cancels_without_reissuing(self):
        self.warm()
        self.worker.answer("OPEN")
        self.a.pulse(T + 10)
        self.a.pulse(T + 11)
        self.assertEqual(len(self.store.state.live()), 1)
        self.store.close()
        self.start(20)
        self.feed(mark(20), book(20), trade(21, "arrival", "1"))
        self.a.pulse(T + 150)
        self.assertFalse(self.store.state.fills)
        self.assertFalse(self.store.state.live())
        self.assertEqual(len(self.store.state.orders), 1)
        self.assertEqual(self.entries("result")[0]["outcome"], "APPROVED")
        self.report(220)

    def test_resume_long_outage_retains_stop_new_price_drives_exit_only(self):
        self.opened()
        known = self.a.recorder.previous
        self.a.close(T + 140)
        self.store.close()
        start = 8 * 3600000
        self.start(start)
        self.assertEqual(self.a.recorder.previous, known)
        self.assertEqual(self.store.state.plan.stop, Decimal("47501"))
        self.assertEqual(self.store.state.account.qty, Decimal("0.01"))
        self.assertEqual(self.a.feed.diagnostics["unconfirmed_hours_at_resume"], 8)
        self.assertFalse(self.store.state.funding)
        old = next(stream(book(start - 50)))
        old["recv_ms"] = T + start
        self.assertEqual(self.a.add(old)[0], "before_gap")
        self.feed(mark(start + 1, "47200"))
        self.a.pulse(T + start + 300)
        self.assertEqual(len(self.store.state.fills), 1)
        self.assertFalse(self.worker.requests)
        self.feed(book(start + 400, "47199", "47201"))
        self.a.pulse(T + start + 600)
        self.assertFalse(self.store.state.account.qty)
        self.assertEqual([f["px"] for f in self.store.state.fills], [Decimal("48001"), Decimal("47199")])
        self.assertTrue(self.store.state.rounds[-1]["uncertain"])
        self.assertEqual(len(self.a.rounds), 1)
        r = self.report(start + 660)
        self.assertEqual(r["transitions"][0]["kind"], "RESUME")
        self.assertTrue(r["transitions"][0]["prior_closed"])

    def test_partial_maker_then_new_provider_preserves_only_proven_qty(self):
        self.feed(mark(0), book(0, buy_qty="0.002"))
        self.a.pulse(T + 1)
        self.worker.answer(
            "OPEN",
            execution="ALO",
            limit_px="47999",
            rest_ttl_ms=180000,
            basis_tf="4h",
            horizon_min=720,
        )
        self.a.pulse(T + 10)
        self.feed(trade(200, "part", "0.004"))
        self.a.pulse(T + 201)
        self.assertEqual(self.store.state.account.qty, Decimal("0.002"))
        original = self.store.decision_checkpoint()["recorder"]["opening"]
        self.assertEqual(original["plan_id"], self.store.state.plan.plan_id)
        self.assertEqual(original["notes"]["horizon_min"], 720)
        self.assertEqual(self.store.state.plan.started_ms, T + 200)
        self.store.close()
        self.start(500, model="qwen")
        self.feed(mark(500), book(500), trade(500, "next", "0.2", px="48000"))
        self.a.pulse(T + 750)
        self.assertEqual(self.store.state.account.qty, Decimal("0.002"))
        self.assertEqual(self.store.state.plan.stop, Decimal("47499"))
        self.assertFalse(self.store.state.live())
        self.assertIn("HANDOVER", self.entries("wake")[-1]["reasons"])
        self.assertTrue(self.worker.requests[-1]["held"])
        self.assertEqual(self.a.recorder.to_dict()["opening"], original)
        self.assertEqual(self.store.state.plan.started_ms, T + 200)
        body = self.worker.requests[-1]["messages"][-1]["content"]
        self.assertIn("仍有持仓", body)
        self.assertIn("活动委托1→", body)
        for phrase in ("买盘消失", '"basis_tf":"4h"', '"horizon_min":720'):
            self.assertIn(phrase, body)
        self.report(800)

    def test_rollback_of_gap_keeps_pending_request_until_successful_recovery(self):
        self.warm()
        original = self.store.decision_checkpoint()
        with patch.object(self.store, "_stage_decisions", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                LiveSession(
                    self.store,
                    Controlled(self.store),
                    payload=self.payload,
                    start_ms=T + 200,
                    resume=True,
                )
        self.assertEqual(self.store.decision_checkpoint(), original)
        self.assertFalse(self.entries("result"))
        self.store.close()
        self.start(300)
        self.assertEqual(len(self.entries("result")), 1)
        self.report(400)

    def test_clock_rollback_and_changed_init_never_write(self):
        self.warm()
        for now, payload in [
            (T, self.payload),
            (T + 1, self.payload),
            (T + 500, self.payload | {"initial_cash": "9999"}),
        ]:
            with self.assertRaises(ValueError):
                LiveSession(
                    self.store, Controlled(self.store), payload=payload, start_ms=now, resume=True
                )
        self.assertEqual(self.store.last_batch, 1)

    def test_old_news_checkpoint_migrates_once_without_reader_or_cursor_loss(self):
        self.warm()
        self.worker.answer()
        self.a.pulse(T + 10)
        self.a.pulse(T + 11)
        old = dict(cursor=3, sent=[], anchor="a" * 64)
        stage = self.store._stage_decisions

        def legacy(cp, log):
            cp["runtime"]["news"] = old
            cp["recorder"]["previous"]["news"] = 2
            for field in ("calendar_state", "cooldown", "cooldown_clear"):
                cp.pop(field)
            return stage(cp, log)

        with patch.object(self.store, "_stage_decisions", side_effect=legacy):
            self.a.close(T + 20)
        original = self.entries("frame")
        self.store.close()
        for at in (100, 200):
            self.start(at)
            self.warm(at)
            self.assertEqual(self.entries("frame")[0], original[0])
            self.assertEqual(self.worker.requests[-1]["cut"]["news"], 0)
            self.assertEqual(self.a.recorder.previous.news, 0)
            self.assertEqual(self.entries("retired_news"), [dict(acknowledged=2, reader=old)])
            r = self.report(at + 20)
            self.assertEqual(r["runtime"]["legacy_news"], self.entries("retired_news")[0])
            self.store.close()
