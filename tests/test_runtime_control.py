"""Operator requests run at the same serial boundary as quotes and model replies."""

from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from fly.runtime.session import LiveSession
from fly.runtime.worker import Completion
from fly.store import Store
from fly.strategies import payload
from tests.market.test_paper import SCRIPT, T, book, gap, mark, stream, trade
from tests.test_decision_protocol import raw
from tests.test_runtime_session import Controlled


class PaperControlTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(Store(root / "paper.sqlite", compact=True))
        self.payload = json.loads(SCRIPT.read_text().splitlines()[0])["payload"] | dict(
            execution_version=2
        )

    def start(self, *, held=False, at=0):
        if held:
            self.payload.update(position=dict(qty="0.01", entry_px="48000"))
        self.worker = Controlled(self.db)
        self.actor = LiveSession(
            self.db, self.worker, start_ms=T + at, payload=self.payload, resume=bool(at)
        )

    def feed(self, *rows):
        for row in stream(*rows):
            self.actor.add(row)

    def tick(self, at):
        self.actor.pulse(T + at)

    def control(self, action, at):
        self.actor.control(action, T + at)
        self.assertEqual(self.actor.control_pending, action)
        self.tick(at + 1)

    def warm(self, *, held=False):
        self.start(held=held)
        self.feed(mark(0), book(0))
        self.tick(1)
        self.assertEqual(len(self.worker.requests), 1)

    def finish(self, at):
        self.actor.close(T + at)
        self.assertTrue(self.db.verify())

    def test_pause_supersedes_open_reply_already_polled_same_ms_and_mutes_flat_account(self):
        self.warm()
        self.worker.answer("OPEN")
        self.tick(10)
        self.control("pause", 10)
        self.assertEqual(self.db.state.mode, "PAUSED")
        self.assertEqual(self.actor.log["result"]["reason"], "STALE_REQUEST")
        self.assertIsNone(self.actor.pending)
        self.feed(mark(50, "48600"), book(50, "48599", "48601"))
        self.tick(150)
        self.assertFalse(self.db.state.orders)
        self.assertEqual(len(self.worker.requests), 1)
        self.control("resume", 151)
        self.assertEqual(self.db.state.mode, "RUNNING")
        self.assertEqual(len(self.worker.requests), 2)
        self.assertIn("OPEN", self.worker.requests[-1]["actions"])
        body = self.worker.requests[-1]["messages"][-1]["content"]
        self.assertIn("解除暂停", body)
        self.assertIn("当前空仓", body)
        self.finish(160)

    def test_paused_position_can_close_while_old_call_cannot_act(self):
        self.warm(held=True)
        self.control("pause", 20)
        self.assertIn("d-" + self.worker.requests[0]["snapshot_hash"], self.worker.cancelled)
        self.worker.answer("CLOSE", held=True)
        self.feed(book(30))
        self.tick(31)
        self.assertEqual(len(self.worker.requests), 2)
        request = self.worker.requests[-1]
        self.assertIn("暂停开仓与加仓", request["messages"][-1]["content"])
        self.assertEqual(set(request["actions"]), {"REDUCE", "CLOSE", "WAIT"})
        self.assertFalse(self.db.state.orders)
        self.worker.answer("CLOSE", held=True)
        self.tick(40)
        self.tick(141)
        self.assertFalse(self.db.state.account.qty)
        self.assertEqual(self.db.state.mode, "PAUSED")
        self.assertEqual(len(self.worker.requests), 2)
        self.finish(150)

    def test_pause_cancels_only_unfilled_remainder_and_keeps_stop(self):
        self.start()
        self.feed(mark(0), book(0, buy_qty="0.002"))
        self.tick(1)
        self.worker.answer("OPEN", execution="ALO", limit_px="47999", rest_ttl_ms=180000)
        self.tick(10)
        self.feed(trade(200, "fill", "0.004"), book(210))
        self.control("pause", 220)
        self.tick(251)
        self.assertFalse(self.db.state.live())
        self.assertEqual(self.db.state.account.qty, Decimal("0.002"))
        self.assertNotIn("ADD", self.worker.requests[-1]["actions"])
        self.feed(mark(300, "47400"), book(300, "47399", "47401"))
        self.tick(401)
        self.assertEqual(self.db.state.mode, "PAUSED")
        self.assertEqual(self.db.state.rounds[-1]["reason"], "STOP")
        self.assertFalse(self.db.state.account.qty)
        self.finish(410)

    def test_resume_waits_for_cancel_receipt_even_without_another_market_packet(self):
        self.warm()
        self.worker.answer("OPEN", execution="ALO", limit_px="47999", rest_ttl_ms=180000)
        self.tick(10)
        self.tick(111)
        self.control("pause", 120)
        self.assertEqual(self.db.state.live()[0].status, "CANCEL_PENDING")
        self.control("resume", 130)
        self.assertEqual(self.actor.control_pending, "resume")
        self.assertEqual(self.db.state.mode, "PAUSED")
        self.tick(151)
        self.tick(152)
        self.assertFalse(self.db.state.live())
        self.assertIsNone(self.actor.control_pending)
        self.assertEqual(self.db.state.mode, "RUNNING")
        self.assertEqual(len(self.worker.requests), 2)
        self.finish(160)

    def test_partial_fill_during_cancel_immediately_wakes_position_management(self):
        self.start()
        self.feed(mark(0), book(0, buy_qty="0.002"))
        self.tick(1)
        self.worker.answer("OPEN", execution="ALO", limit_px="47999", rest_ttl_ms=180000)
        self.tick(10)
        self.tick(111)
        self.control("pause", 120)
        self.feed(trade(130, "late", "0.004"), book(130))
        self.tick(131)
        self.assertEqual(self.db.state.account.qty, Decimal("0.002"))
        self.assertEqual(self.db.state.mode, "PAUSED")
        self.assertEqual(len(self.worker.requests), 2)
        self.assertIn("CLOSE", self.worker.requests[-1]["actions"])
        self.assertNotIn("ADD", self.worker.requests[-1]["actions"])
        self.finish(160)

    def test_active_strategy_can_tighten_stop_while_paused(self):
        self.payload = payload("aggressive")
        self.warm()
        self.worker.answer(
            "OPEN",
            qty="0.03",
            style_use="APPLIED",
            plan=dict(allow_adverse_add=True, max_added_qty="0.01", stop_mark_px="47500", risk_usd="25"),
        )
        self.tick(10)
        self.tick(111)
        self.assertEqual(self.db.state.account.qty, Decimal("0.03"))
        self.assertIn("ENTRY_RESULT", self.actor.log["wake"]["reasons"])
        self.worker.answer("WAIT", held=True)
        self.tick(115)
        self.tick(116)
        self.assertEqual(self.actor.log["result"]["outcome"], "ACCEPTED")
        self.control("pause", 120)
        request = self.worker.requests[-1]
        self.assertEqual(set(request["actions"]), {"PROTECT", "REDUCE", "CLOSE", "WAIT", "MANAGE"})
        self.assertIn("禁增仓及改增仓单", request["messages"][-1]["content"])
        self.assertIn("防御减仓", request["messages"][-1]["content"])
        data = dict(
            id=request["id"],
            action="PROTECT",
            stop_mark_px="47700",
            why="保护已有仓位",
            next_min=5,
            ttl_ms=5000,
            plan_state="valid",
            style_use="APPLIED",
        )
        self.worker.ready = Completion("d-" + request["snapshot_hash"], "CANDIDATE", raw(data))
        self.tick(130)
        self.tick(131)
        self.assertEqual(self.db.state.plan.stop, Decimal("47700"))
        self.control("stop", 140)
        self.tick(241)
        self.assertEqual(self.db.state.mode, "STOPPED")
        self.assertEqual(len(self.worker.requests), 3)
        self.finish(250)

    def test_stop_survives_gap_partial_close_restart_and_does_not_prompt(self):
        self.warm(held=True)
        self.feed(gap(10, "book"))
        self.control("stop", 20)
        self.assertIsNone(self.actor.control_pending)
        self.assertEqual(self.db.state.mode, "STOPPING")
        with self.assertRaisesRegex(ValueError, "FLATTEN_IN_PROGRESS"):
            self.actor.control("resume", T + 22)
        self.worker.answer("CLOSE", held=True)
        self.tick(50)
        self.tick(25_000)
        self.assertEqual(self.db.state.account.qty, Decimal("0.01"))
        self.feed(gap(25_005, "book", False), mark(25_010), book(25_010, buy_qty="0.003"))
        self.tick(25_111)
        self.assertEqual(self.db.state.account.qty, Decimal("0.007"))
        self.assertEqual(self.db.state.mode, "STOPPING")
        self.assertEqual(len(self.worker.requests), 1)
        self.finish(25_120)
        self.start(at=26_000)
        self.feed(mark(26_010), book(26_010))
        self.tick(26_111)
        self.assertEqual(self.db.state.mode, "STOPPED")
        self.assertEqual(self.db.state.rounds[-1]["reason"], "MANUAL")
        self.assertFalse(self.db.state.account.qty or self.db.state.live() or self.worker.requests)
        self.finish(26_120)
        self.start(at=27_000)
        self.actor.control("start", T + 27_000)
        self.tick(27_001)
        self.assertEqual(self.actor.control_pending, "start")
        self.assertEqual(self.db.state.mode, "STOPPED")
        self.feed(book(27_010), mark(27_020))
        self.tick(27_021)
        self.assertEqual(self.db.state.mode, "RUNNING")
        self.assertIsNone(self.actor.control_pending)
        self.assertEqual(len(self.worker.requests), 1)
        body = self.worker.requests[0]["messages"][-1]["content"]
        self.assertIn("停止后重新启动", body)
        self.assertIn("旧仓已平，当前空仓", body)
        self.finish(27_030)

    def test_paused_restart_only_wakes_to_manage_existing_position(self):
        self.warm(held=True)
        self.control("pause", 20)
        self.finish(25)
        self.start(at=1_000)
        self.assertFalse(self.worker.requests)
        self.feed(mark(1_010), book(1_010))
        self.tick(1_011)
        self.assertEqual(self.db.state.mode, "PAUSED")
        self.assertEqual(len(self.worker.requests), 1)
        req = self.worker.requests[0]
        self.assertNotIn("ADD", req["actions"])
        self.assertNotIn("OPEN", req["actions"])
        for phrase in ("暂停开仓与加仓", "仍有持仓", "引擎重启"):
            self.assertIn(phrase, req["messages"][-1]["content"])
        self.finish(1_020)

    def test_resume_timeout_leaves_previous_mode_until_another_request(self):
        self.warm()
        self.control("pause", 10)
        self.worker.answer()
        self.tick(20)
        self.feed(gap(30, "book"))
        self.control("resume", 40)
        self.assertEqual(self.actor.control_pending, "resume")
        self.tick(20_040)
        self.assertIsNone(self.actor.control_pending)
        self.feed(gap(20_045, "book", False), mark(20_050), book(20_050))
        self.tick(20_051)
        self.assertEqual(self.db.state.mode, "PAUSED")
        self.assertEqual(len(self.worker.requests), 1)
        self.control("resume", 20_060)
        self.assertEqual(self.db.state.mode, "RUNNING")
        self.assertEqual(len(self.worker.requests), 2)
        self.finish(20_100)
