"""Style changes preserve a single paper ledger and isolate prompts and reviews."""

from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from fly.decision.context import Texts
from fly.review.brief import window
from fly.runtime.__main__ import _restore_options
from fly.runtime.session import LiveSession
from fly.runtime.strategy import switch_strategy
from fly.store import Store
from fly.strategies import payload
from tests.market.test_paper import T, book, mark, stream
from tests.test_runtime_session import Controlled


class StrategyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "paper.sqlite"
        self.initial = payload("aggressive")

    def actor(self, db, at):
        opts = {}
        if at:
            args = SimpleNamespace(trader=None, style=None, send=False, mock=True, db=None)
            initial, _, trader, texts = _restore_options(db, args, None)
            self.assertEqual(initial, self.initial)
            self.assertEqual(trader, db.state.config.strategy)
            opts = dict(resume=True, trader=trader, texts=texts)
        else:
            texts = Texts.read(trader="aggressive", saved_style="已采纳的积极型独立经验")
            opts.update(texts=texts)
        return LiveSession(db, Controlled(db), start_ms=T + at, payload=self.initial, **opts)

    def feed(self, actor, at):
        for row in stream(mark(at), book(at)):
            actor.add(row)
        actor.pulse(T + at + 1)

    def stop(self, *, held=False):
        with Store(self.path, compact=True) as db:
            actor = self.actor(db, 0)
            self.feed(actor, 0)
            if held:
                actor.worker.answer(
                    "OPEN",
                    qty="0.03",
                    style_use="APPLIED",
                    why="旧风格入场信号",
                    plan=dict(
                        allow_adverse_add=False, max_added_qty="0", stop_mark_px="47500"
                    ),
                )
            else:
                actor.worker.answer("WAIT", why="旧风格策略观察")
            actor.pulse(T + 10)
            actor.pulse(T + 111)
            self.assertEqual(bool(db.state.account.qty), held)
            if held:
                self.assertIn("ENTRY_RESULT", actor.log["wake"]["reasons"])
                entry_call = "d-" + actor.worker.requests[-1]["snapshot_hash"]
            requests = len(actor.worker.requests)
            self.assertEqual(requests, 2 if held else 1)
            actor.review = dict(rollback="积极型上一个版本")
            actor.observations = dict(recent=["旧风格复盘"])
            actor.control("switch", T + 120)
            actor.pulse(T + 221)
            self.assertEqual(db.state.mode, "STOPPED")
            self.assertEqual(len(actor.worker.requests), requests)
            if held:
                self.assertIn(entry_call, actor.worker.cancelled)
            actor.close(T + 230)
            self.assertTrue(db.verify())
            if held:
                self.assertEqual(db.state.rounds[-1]["reason"], "STYLE_SWITCH")
                self.assertLess(db.state.account.cash, Decimal("5000"))
            return db.state.account

    def test_legacy_single_order_preset_needs_no_config_event_on_restart(self):
        self.initial["allow_multiple_resting_orders"] = False
        with Store(self.path, compact=True) as db:
            actor = self.actor(db, 0)
            self.feed(actor, 0)
            actor.worker.answer("WAIT")
            actor.pulse(T + 10)
            actor.close(T + 50)
            self.assertTrue(db.verify())
        with Store(self.path, compact=True) as db:
            args = SimpleNamespace(trader=None, style=None, send=False, mock=True, db=None)
            fresh = payload("aggressive")
            self.assertNotIn("allow_multiple_resting_orders", fresh)
            self.assertEqual(_restore_options(db, args, fresh)[0], self.initial)
            with self.assertRaisesRegex(ValueError, "INIT_MISMATCH"):
                _restore_options(db, args, dict(fresh, initial_cash="123"))
            actor = self.actor(db, 300)
            self.feed(actor, 310)
            actor.close(T + 450)
            self.assertFalse(next(db.history())[0].payload["allow_multiple_resting_orders"])
            self.assertEqual(db.state.config_version, 1)
            self.assertTrue(db.verify())

    def test_position_switch_replay_restart_and_independent_root_prompts(self):
        account = self.stop(held=True)
        at = switch_strategy(self.root, "conservative", now=T + 230, paused=False)
        self.assertEqual(at, T + 231)
        self.assertEqual(switch_strategy(self.root, "conservative", now=T + 232, paused=False), at)
        with Store(self.path, compact=True) as db:
            self.assertTrue(db.verify())
            self.assertEqual(db.state.mode, "STOPPED")
            self.assertEqual(db.state.account, account)
            self.assertEqual(len(db.state.fills), 2)
            self.assertEqual(db.state.config_version, 2)
            self.assertEqual(db.state.config.strategy, "conservative")
            self.assertEqual(db.state.config.exposure_target, Decimal("0.60"))
            self.assertEqual(db.state.config.first_multiple, Decimal("0.20"))
            self.assertEqual(db.state.config.risk_target["value"], "0.005")
            self.assertEqual(db.state.config.adverse_limit, 2)
            cp = db.decision_checkpoint()
            self.assertEqual(cp["style"], Texts.read(trader="conservative").style)
            self.assertEqual(cp["runtime"]["observations"], {})
            self.assertFalse(cp["runtime"]["review"]["rollback"])
            self.assertIsNone(cp["recorder"]["opening"])
            self.assertIsNone(cp["recorder"]["prior"])
            self.assertFalse(cp["watch"]["conditions"])
            self.assertFalse(cp["scheduler"]["scheduled"])
            self.assertIsNone(window(db, preview=True)["current_style"])
            actor = self.actor(db, 300)
            actor.control("start", T + 300)
            self.feed(actor, 310)
            item = actor.worker.requests[0]
            self.assertEqual(item["strategy"], "conservative")
            msg = item["messages"][-1]["content"]
            self.assertIn("已切换至保守型，旧仓已平，当前空仓", msg)
            self.assertIn("旧决策和交易计划已失效", msg)
            self.assertNotIn("旧风格入场信号", msg)
            actor.worker.answer()
            actor.pulse(T + 320)
            actor.pulse(T + 321)
            brief = window(db, preview=True)
            self.assertEqual(brief["start_ms"], at)
            self.assertEqual(brief["strategy"], "conservative")
            self.assertEqual(brief["stats"]["decisions"], 1)
            self.assertEqual(brief["stats"]["closed"], 0)
            self.assertFalse(brief["rounds"])
            actor.control("switch", T + 330)
            actor.close(T + 340)
        switch_strategy(self.root, "aggressive", now=T + 350, paused=True)
        with Store(self.path, compact=True) as db:
            self.assertEqual(db.state.account, account)
            self.assertEqual(db.state.mode, "PAUSED")
            self.assertEqual(db.state.config.exposure_target, Decimal("5"))
            self.assertEqual(db.state.config.adverse_limit, 5)
            actor = self.actor(db, 400)
            self.feed(actor, 410)
            self.assertEqual(actor.worker.requests, [])
            self.assertEqual(actor.review["rollback"], "积极型上一个版本")
            actor.control("resume", T + 420)
            actor.pulse(T + 421)
            item = actor.worker.requests[0]
            self.assertIn("已采纳的积极型独立经验", item["messages"][1]["content"])
            self.assertIn("已切换至积极型，当前空仓", item["messages"][-1]["content"])
            self.assertNotIn("旧仓已平", item["messages"][-1]["content"])
            actor.close(T + 430)
            self.assertTrue(db.verify())

    def test_notice_survives_unanswered_prompt_and_replay_ignores_later_preset_edits(self):
        self.stop()
        with Store(self.path, compact=True) as db:
            self.assertIn("entry_reference", db.decision_checkpoint())
        switch_strategy(self.root, "conservative", now=T + 250, paused=False)
        with Store(self.path, compact=True) as db:
            self.assertNotIn("entry_reference", db.decision_checkpoint())
            actor = self.actor(db, 300)
            actor.control("start", T + 300)
            self.feed(actor, 310)
            first = actor.worker.requests[0]["messages"][-1]["content"]
            self.assertIn("已切换至保守型，当前空仓", first)
            self.assertNotIn("上轮空仓快照", first)
            actor.close(T + 320)
        with patch.dict("fly.strategies._LIMITS", {"conservative": ("0.15", "0.4", "0.003", 1)}):
            with Store(self.path, compact=True) as db:
                actor = self.actor(db, 400)
                self.feed(actor, 410)
                msg = actor.worker.requests[0]["messages"][-1]["content"]
                self.assertIn("已切换至保守型，当前空仓", msg)
                self.assertNotIn("旧风格策略观察", msg)
                actor.worker.answer()
                actor.pulse(T + 420)
                actor.pulse(T + 421)
                actor.alarm = (T + 440, "RECOVERY")
                self.feed(actor, 440)
                self.assertNotIn("已切换至", actor.worker.requests[-1]["messages"][-1]["content"])
                self.assertEqual(db.state.config.first_multiple, Decimal("0.20"))
                actor.close(T + 450)
                self.assertTrue(db.verify())

    def test_failed_checkpoint_does_not_change_ledger_or_memory(self):
        self.stop()
        with Store(self.path, compact=True) as db:
            old_cp, old_state, last = db.decision_checkpoint(), db.state, db.last_batch
        with patch("fly.runtime.strategy._checkpoint", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                switch_strategy(self.root, "conservative", now=T + 240, paused=False)
        with Store(self.path, compact=True) as db:
            self.assertEqual(db.last_batch, last)
            self.assertEqual(db.state, old_state)
            self.assertEqual(db.decision_checkpoint(), old_cp)
            self.assertTrue(db.verify())

    def test_active_writer_and_paused_without_settled_stop_cannot_switch(self):
        with Store(self.path, compact=True) as db:
            actor = self.actor(db, 0)
            self.feed(actor, 0)
            with self.assertRaisesRegex(RuntimeError, "WRITER_ALREADY_ACTIVE"):
                switch_strategy(self.root, "conservative", now=T + 50, paused=False)
            actor.control("pause", T + 55)
            actor.close(T + 60)
        with self.assertRaisesRegex(ValueError, "STRATEGY_REQUIRES_STOPPED"):
            switch_strategy(self.root, "conservative", now=T + 70, paused=True)
