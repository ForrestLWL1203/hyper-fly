"""Offline migrations use the real paper ledger, scheduler and recovery cut."""
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fly import control
from fly.decision.context import Texts
from fly.deployed import _committed
from fly.runtime.mode import scheduler
from fly.runtime.session import LiveSession
from fly.runtime.strategy import switch_strategy
from fly.store import Store
from fly.strategies import payload
from tests.market.test_paper import T, stream
from tests.test_conditional_session import proposal, tick
from tests.test_runtime_session import Controlled


class ModeTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "account"
        self.path = self.root / "paper.sqlite"
        self.initial = payload("aggressive")

    def start(self, db):
        texts = Texts.read(trader="aggressive", saved_style="旧经验保留，next_min 按旧约定。")
        actor = LiveSession(db, Controlled(db), start_ms=T, payload=self.initial, texts=texts)
        for packet in stream(*tick(0, 48000)):
            actor.add(packet)
        actor.pulse(T + 1)
        return actor

    def stopped(self):
        with Store(self.path, compact=True) as db:
            actor = self.start(db)
            actor.worker.answer("WAIT")
            actor.pulse(T + 10)
            actor.review = dict(rollback="独立旧版准则", end_ms=T)
            actor.control("stop", T + 20)
            actor.close(T + 30)
            cp = db.decision_checkpoint()
            self.assertEqual(db.state.mode, "STOPPED")
            return cp

    def test_round_trip_same_ledger_no_model_or_memory_change(self):
        before = self.stopped()
        self.assertEqual(_committed(self.root), ("aggressive", "STOPPED"))
        legacy = scheduler(self.root)
        self.assertEqual(legacy["mode"], "legacy")
        self.assertNotIn("旧经验", str(legacy))
        self.assertEqual(legacy["memory"]["aggressive"]["legacy_fields"], ["next_min"])
        plan = scheduler(self.root, "plan")
        self.assertEqual(plan["mode"], "plan")
        self.assertEqual(scheduler(self.root, "plan"), plan)
        with Store(self.path, compact=True) as db:
            cp = db.decision_checkpoint()
            self.assertEqual(cp["runtime"]["review"], before["runtime"]["review"])
            self.assertEqual(cp["style"], before["style"])
            self.assertEqual(cp["recorder"]["session"], before["recorder"]["session"])
            self.assertFalse(cp["watch"]["conditions"])
            self.assertFalse(cp["recorder"]["prior"])
            self.assertNotIn("entry_reference", cp)
            self.assertEqual(cp["runtime"]["control_epoch"], before["runtime"].get("control_epoch", 0) + 1)
            self.assertEqual(next(db.decision_log(after_batch=legacy["batch"]))[1]["scheduler_changed"]["target"],
                             "plan")
            # Same startup path as the resident service. No explicit CLI flag.
            actor = LiveSession(db, Controlled(db), start_ms=T + 100, payload=self.initial, resume=True)
            self.assertIsNotNone(actor.plan_run)
            self.assertEqual(actor.recorder.texts.style, before["style"])
            actor.close(T + 110)
            self.assertFalse(actor.worker.requests)
            self.assertTrue(db.verify())
        self.assertEqual(scheduler(self.root, "legacy")["memory"], legacy["memory"])
        with Store(self.path, compact=True) as db:
            actor = LiveSession(db, Controlled(db), start_ms=T + 200, payload=self.initial, resume=True)
            self.assertIsNone(actor.plan_run)
            actor.close(T + 201)
            self.assertTrue(db.verify())

    def test_first_install_uses_existing_preset_and_does_not_start(self):
        (self.root.parent / "runtime.json").write_text('{"mode":"disabled","strategy":"aggressive"}')
        with patch("fly.deployed._credentials", side_effect=AssertionError("credentials")):
            status = scheduler(self.root, "plan", create=True)
        self.assertEqual((status["mode"], status["state"], status["strategy"]), ("plan", "STOPPED", "aggressive"))
        with self.assertRaises(FileExistsError):
            scheduler(self.root, "plan", create=True)
        self.assertEqual(scheduler(self.root), status)
        with Store(self.path, readonly=True) as db:
            self.assertFalse(db.state.fills or db.state.orders or db.state.plan)
            self.assertEqual(db.decision_checkpoint()["index"], 0)
            self.assertTrue(db.verify())

    def test_failed_first_install_does_not_publish_an_account(self):
        with patch("fly.runtime.mode._probe", side_effect=ValueError("CANNOT_RESTORE")):
            with self.assertRaisesRegex(ValueError, "CANNOT_RESTORE"):
                scheduler(self.root, "plan", create=True)
        self.assertFalse(self.root.exists())
        self.root.mkdir()
        with self.assertRaises(FileExistsError):
            scheduler(self.root, "plan", create=True)
        self.assertFalse(self.path.exists())

    def test_strategy_switch_keeps_mode_but_no_cross_style_evidence(self):
        before = self.stopped()
        scheduler(self.root, "plan")
        switch_strategy(self.root, "conservative", now=T + 40, paused=False)
        status = scheduler(self.root)
        self.assertEqual(status["mode"], "plan")
        self.assertEqual(status["strategy"], "conservative")
        self.assertFalse(status["memory"]["aggressive"]["active"])
        self.assertNotEqual(status["memory"]["aggressive"]["saved"], status["memory"]["conservative"]["saved"])
        scheduler(self.root, "legacy")
        switch_strategy(self.root, "aggressive", now=T + 60, paused=False)
        with Store(self.path, compact=True) as db:
            self.assertEqual(db.decision_checkpoint()["style"], before["style"])
            self.assertEqual(db.decision_checkpoint()["runtime"]["review"]["rollback"], "独立旧版准则")
            self.assertTrue(db.verify())

    def test_disallow_legacy_in_flight_and_implicit_upgrade(self):
        with Store(self.path, compact=True) as db:
            self.start(db)
            before = db.decision_checkpoint()
            self.assertTrue(before["in_flight"])
            with self.assertRaisesRegex(ValueError, "OFFLINE_PLAN_SWITCH_REQUIRED"):
                LiveSession(db, Controlled(db), start_ms=T + 200, payload=self.initial, resume=True, plan_mode=True)
            self.assertEqual(db.decision_checkpoint(), before)
        with self.assertRaisesRegex(ValueError, "MODE_REQUEST_IN_FLIGHT"):
            scheduler(self.root, "plan")
        with Store(self.path, readonly=True) as db:
            self.assertEqual(db.decision_checkpoint(), before)

    def test_armed_condition_cannot_be_cancelled_by_migration(self):
        with Store(self.path, compact=True) as db:
            actor = self.start(db)
            actor.worker.answer("OPEN", **proposal())
            actor.pulse(T + 10)
            actor.pulse(T + 11)
            self.assertTrue(db.state.live()[0].awaiting_trigger)
            before = db.last_batch
        with self.assertRaisesRegex(ValueError, "MODE_REQUIRES_SETTLED"):
            scheduler(self.root, "plan")
        with Store(self.path, readonly=True) as db:
            self.assertEqual(db.last_batch, before)
            self.assertTrue(db.state.live()[0].awaiting_trigger)

    def test_held_account_does_not_lose_protection_or_orders(self):
        with Store(self.path, compact=True) as db:
            actor = self.start(db)
            actor.worker.answer("OPEN", qty="0.03", plan=dict(stop_mark_px="47500"))
            actor.pulse(T + 10)
            actor.pulse(T + 111)
            self.assertTrue(db.state.account.qty)
            actor.close(T + 120)
            before = db.state.plan
        with self.assertRaisesRegex(ValueError, "MODE_REQUIRES_SETTLED"):
            scheduler(self.root, "plan")
        with Store(self.path, readonly=True) as db:
            self.assertEqual(db.state.plan, before)
            self.assertEqual(db.state.plan.stop, 47500)

    def test_baseline_cannot_be_converted_or_loaded_by_deployed_owner(self):
        with Store(self.path, compact=True) as db:
            actor = LiveSession(db, Controlled(db), start_ms=T, payload=self.initial, plan_mode=True)
            actor.plan_run.set_baseline("A")
            actor.control("stop", T)
            actor.close(T)
        self.assertEqual(scheduler(self.root)["baseline"], "A")
        with self.assertRaisesRegex(ValueError, "BASELINE_LOCKED"):
            scheduler(self.root, "legacy")
        with self.assertRaisesRegex(ValueError, "BASELINE_LOCKED"):
            switch_strategy(self.root, "conservative", now=T + 100, paused=False)
        with self.assertRaisesRegex(ValueError, "OFFLINE_BASELINE_ONLY"):
            _committed(self.root)
        self.assertEqual(scheduler(self.root)["baseline"], "A")

    def test_lease_pending_control_and_recovery_failure_leave_checkpoint_intact(self):
        before = self.stopped()
        with patch("fly.runtime.mode.LiveSession", side_effect=ValueError("CANNOT_RESTORE")):
            with self.assertRaisesRegex(ValueError, "CANNOT_RESTORE"):
                scheduler(self.root, "plan")
        with control.owner(self.root, mode="STOPPED", strategy="aggressive", model="test") as mailbox:
            with self.assertRaisesRegex(ValueError, "WRITER_ALREADY_ACTIVE"):
                scheduler(self.root, "plan")
            control.submit(self.root, "switch", mailbox.read()["revision"], strategy="conservative")
        with self.assertRaisesRegex(ValueError, "MODE_CONTROL_PENDING"):
            scheduler(self.root, "plan")
        with Store(self.path, readonly=True) as db:
            self.assertEqual(db.decision_checkpoint(), before)
            self.assertTrue(db.verify())
