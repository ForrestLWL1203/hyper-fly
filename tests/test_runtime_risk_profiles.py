"""Risk edits are durable inputs to the next round, never mutable live stops."""

from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fly.model import Config, Event
from fly.runtime.preferences import preference_path, save_preferences
from fly.runtime.risk_settings import risk_change, risk_preset
from fly.runtime.session import LiveSession
from fly.runtime.settings import SessionSettings
from fly.runtime.strategy import switch_strategy
from fly.store import Store
from fly.strategies import payload
from tests.market.test_paper import T, book, mark, stream
from tests.test_runtime_session import Controlled


FAST = dict(first_multiple="0.7", exposure_multiple="3", risk_fraction="0.012")
SAFE = dict(first_multiple="0.1", exposure_multiple="0.5", risk_fraction="0.004")
PROFILES = dict(aggressive=FAST, conservative=SAFE)


class RiskProfileTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "account"
        self.path = self.root / "paper.sqlite"
        self.initial = payload("aggressive")

    def actor(self, db, at=0):
        return LiveSession(
            db, Controlled(db), start_ms=T + at, payload=self.initial, resume=bool(at)
        )

    def feed(self, actor, at, price=48000):
        for row in stream(mark(at, str(price)), book(at, str(price - 1), str(price + 1))):
            actor.add(row)
        actor.pulse(T + at + 1)

    def answer_open(self, actor, **extra):
        actor.worker.answer(
            "OPEN",
            qty="0.03",
            style_use="APPLIED",
            why="入场测试",
            plan=dict(
                allow_adverse_add=False, max_added_qty="0", stop_mark_px="47500"
            ),
            **extra,
        )
        actor.pulse(T + 10)

    def test_precision_and_style_invariants(self):
        for fields in (
            dict(first_multiple=0.1),
            dict(first_multiple="3.01"),
            dict(exposure_multiple="0"),
            dict(risk_fraction="0"),
            dict(risk_fraction="1.0001"),
            dict(adverse_limit=7),
            dict(leverage="15"),
        ):
            with self.subTest(fields=fields), self.assertRaises(ValueError):
                risk_preset("aggressive", FAST | fields)
        cfg, _ = Config.initial(self.initial)
        change = risk_change(cfg, PROFILES)["risk_profile"]
        with self.assertRaisesRegex(ValueError, "STRATEGY_MISMATCH"):
            cfg.with_risk_profile(dict(change, strategy="conservative"))
        with self.assertRaisesRegex(ValueError, "INVALID_RISK_PROFILE"):
            cfg.with_risk_profile(dict(change, exposure_hard="4"))
        with self.assertRaisesRegex(ValueError, "UNKNOWN_FIELD"):
            cfg.with_risk_profile(dict(change, adverse_limit=20))
        self.assertIsNone(risk_change(cfg, {"conservative": SAFE}))

    def test_first_prompt_and_restart_use_saved_profile_exactly_once(self):
        save_preferences(self.root, 0, profiles=PROFILES, review=None)
        self.assertFalse(self.root.exists())
        for at in (0, 300):
            with Store(self.path, compact=True) as db:
                actor = self.actor(db, at)
                actor.settings = SessionSettings(actor, self.root, controlled=True)
                self.feed(actor, at)
                msg = actor.worker.requests[0]["messages"][-1]["content"]
                self.assertIn("首仓≤0.7倍权益", msg)
                self.assertIn("首仓qty参考(按报价上浮0.5%留量) 多0.07255BTC@48001 空0.07255BTC@47999", msg)
                self.assertNotIn("理论余", msg)
                self.assertIn("计划亏损上限60 USD", msg)
                self.assertIn("敞口目标/硬限3/3.3倍", msg)
                self.assertIn("逆势上限5次", msg)
                self.assertEqual(next(db.history())[0].payload, self.initial)
                self.assertEqual(db.state.config_version, 2)
                actor.set_risk_profiles(dict(aggressive=dict(FAST, first_multiple="0.700")))
                self.feed(actor, at + 20)
                self.assertEqual(actor.worker.cancelled, [])
                actor.close(T + at + 50)
                self.assertTrue(db.verify())

    def test_edit_between_receipt_and_admission_cannot_create_an_old_round(self):
        with Store(self.path, compact=True) as db:
            actor = self.actor(db)
            self.feed(actor, 0)
            self.answer_open(actor)
            actor.set_risk_profiles(PROFILES)
            actor.pulse(T + 11)
            actor.pulse(T + 12)
            self.assertEqual(db.state.config_version, 2)
            self.assertFalse(db.state.account.qty or db.state.orders)
            self.assertEqual(len(actor.worker.requests), 2)
            self.assertIn("首仓≤0.7倍", actor.worker.requests[-1]["messages"][-1]["content"])
            actor.close(T + 30)
            self.assertTrue(db.verify())

    def test_lower_cap_saved_after_worker_poll_blocks_the_old_order_without_watcher(self):
        with Store(self.path, compact=True) as db:
            actor = self.actor(db)
            actor.settings = SessionSettings(actor, self.root, controlled=True)
            self.feed(actor, 0)
            self.answer_open(actor)
            save_preferences(self.root, 0, profiles={"aggressive": SAFE}, review=None)
            actor.pulse(T + 11)
            self.assertEqual(actor.log["result"]["reason"], "RISK_PROFILE_CHANGED")
            actor.pulse(T + 12)
            self.assertEqual(db.state.config.first_multiple, D("0.1"))
            self.assertIn("多0.01036BTC", actor.worker.requests[-1]["messages"][-1]["content"])
            actor.pulse(T + 111)
            self.assertFalse(db.state.orders or db.state.account.qty)
            self.assertEqual(len(actor.worker.requests), 2)
            actor.close(T + 120)
            self.assertTrue(db.verify())

    def test_inactive_style_and_reverted_edits_do_not_cancel_or_repeat_a_call(self):
        with Store(self.path, compact=True) as db:
            actor = self.actor(db)
            actor.settings = SessionSettings(actor, self.root, controlled=True)
            self.feed(actor, 0)
            self.answer_open(actor)
            save_preferences(self.root, 0, profiles=PROFILES, review=None)
            original = dict(first_multiple="1", exposure_multiple="5", risk_fraction="0.02")
            save_preferences(self.root, 1, profiles={"aggressive": original}, review=None)
            actor.pulse(T + 11)
            self.assertEqual(actor.log["result"]["outcome"], "APPROVED")
            self.assertEqual(actor.settings.snapshot()["revision"], 2)
            self.assertEqual(db.state.config_version, 1)
            self.assertEqual(len(actor.worker.requests), 1)
            self.assertFalse(actor.worker.cancelled)
            actor.close(T + 12)
            self.assertTrue(db.verify())

    def test_entry_checks_do_not_poll_on_ticks_or_replace_idle_wait_reservations(self):
        with Store(self.path, compact=True) as db:
            actor = self.actor(db)
            actor.settings = SessionSettings(actor, self.root, controlled=True)
            self.feed(actor, 0)
            actor.worker.answer("WAIT", next_min=30)
            actor.pulse(T + 10)
            actor.pulse(T + 11)
            wake = actor.scheduler.next_due_ms
            with patch.object(actor.settings, "_stamp", side_effect=AssertionError):
                for at in range(20, 100, 5):
                    self.feed(actor, at)
            save_preferences(self.root, 0, profiles=PROFILES, review=None)
            self.assertTrue(actor.settings.sync_for_entry())
            actor.pulse(T + 110)
            self.assertEqual(db.state.config.first_multiple, D("0.7"))
            self.assertEqual(actor.scheduler.next_due_ms, wake)
            self.assertEqual(len(actor.worker.requests), 1)
            actor.close(T + 120)
            self.assertTrue(db.verify())

    def test_bad_file_during_admission_blocks_new_risk_without_a_busy_retry(self):
        with Store(self.path, compact=True) as db:
            actor = self.actor(db)
            actor.settings = SessionSettings(actor, self.root, controlled=True)
            self.feed(actor, 0)
            self.answer_open(actor)
            save_preferences(self.root, 0, profiles=PROFILES, review=None)
            self.assertTrue(actor.settings.sync_for_entry())
            path = preference_path(self.root)
            saved = path.read_bytes()
            path.write_text("{")
            actor.pulse(T + 11)
            self.assertEqual(actor.log["result"]["reason"], "SETTINGS_UNAVAILABLE")
            batch = db.last_batch
            for i in range(12, 30):
                actor.pulse(T + i)
            self.assertEqual(db.last_batch, batch)
            self.assertFalse(db.state.orders or actor.failed)
            path.write_bytes(saved)
            self.assertTrue(actor.settings.sync_for_entry())
            actor.pulse(T + 31)
            self.assertEqual(db.state.config.first_multiple, D("0.7"))
            self.assertEqual(len(actor.worker.requests), 1)
            actor.close(T + 40)
            self.assertTrue(db.verify())

    def test_last_edit_during_manual_exit_precedes_the_first_flat_prompt(self):
        with Store(self.path, compact=True) as db:
            actor = self.actor(db)
            actor.settings = SessionSettings(actor, self.root, controlled=True)
            self.feed(actor, 0)
            self.answer_open(actor)
            actor.pulse(T + 111)
            save_preferences(self.root, 0, profiles=PROFILES, review=None)
            self.assertTrue(actor.settings.sync_for_entry())
            actor.worker.answer("WAIT", held=True)
            actor.pulse(T + 115)
            actor.pulse(T + 116)
            self.assertEqual(actor.log["result"]["outcome"], "ACCEPTED")
            self.assertEqual(db.state.config_version, 1)
            actor.control("close", T + 120, request=dict(
                action="MANUAL_CLOSE", plan_id=db.state.plan.plan_id, account_version=db.state.version
            ))
            actor.pulse(T + 121)
            save_preferences(self.root, 1, profiles={"aggressive": SAFE}, review=None)
            actor.pulse(T + 221)
            self.assertEqual(db.state.rounds[-1]["reason"], "MANUAL")
            self.assertEqual(len(actor.worker.requests), 2)
            actor.pulse(T + 222)
            self.assertEqual(len(actor.worker.requests), 3)
            self.assertEqual(db.state.config_version, 2)
            msg = actor.worker.requests[-1]["messages"][-1]["content"]
            self.assertIn("首仓≤0.1倍权益", msg)
            self.assertNotIn("首仓≤0.7倍权益", msg)
            self.assertEqual(db.state.mode, "RUNNING")
            actor.close(T + 240)
            self.assertTrue(db.verify())

    def test_late_old_worker_completion_has_no_authority_after_edit(self):
        with Store(self.path, compact=True) as db:
            actor = self.actor(db)
            self.feed(actor, 0)
            actor.set_risk_profiles(PROFILES)
            actor.pulse(T + 2)
            actor.pulse(T + 3)
            self.assertEqual(len(actor.worker.cancelled), 1)
            self.assertTrue(actor.worker.busy)
            self.answer_open(actor)
            actor.pulse(T + 12)
            self.assertFalse(db.state.orders)
            self.assertEqual(db.state.config_version, 2)
            self.assertIn("首仓≤0.7倍", actor.worker.requests[1]["messages"][-1]["content"])
            actor.close(T + 30)
            self.assertTrue(db.verify())

    def test_unfilled_entry_retains_cancellation_window_then_applies_new_profile(self):
        with Store(self.path, compact=True) as db:
            actor = self.actor(db)
            self.feed(actor, 0)
            self.answer_open(actor, execution="ALO", limit_px="47999", rest_ttl_ms=300)
            actor.pulse(T + 111)
            self.assertFalse(db.state.account.qty)
            self.assertTrue(db.state.live())
            actor.set_risk_profiles(PROFILES)
            actor.pulse(T + 411)
            self.assertEqual(db.state.live()[0].status, "CANCEL_PENDING")
            self.assertEqual(db.state.config_version, 1)
            actor.pulse(T + 441)
            actor.pulse(T + 442)
            self.assertFalse(db.state.live())
            self.assertEqual(db.state.config_version, 2)
            actor.close(T + 460)
            self.assertTrue(db.verify())

    def test_live_round_survives_restart_and_latest_limits_follow_final_exit(self):
        with Store(self.path, compact=True) as db:
            actor = self.actor(db)
            self.feed(actor, 0)
            self.answer_open(actor)
            actor.pulse(T + 111)
            actor.set_risk_profiles(dict(aggressive=SAFE))
            invalid = Event(
                "invalid",
                db.state.seq + 1,
                T + 112,
                "ConfigChanged",
                risk_change(db.state.config, PROFILES),
            )
            with self.assertRaisesRegex(ValueError, "RISK_REQUIRES_SETTLED_ACCOUNT"):
                db.preview([invalid])
            actor.close(T + 130)
            self.assertEqual(db.state.config_version, 1)
            self.assertTrue(db.verify())
        with Store(self.path, compact=True) as db:
            actor = self.actor(db, 200)
            actor.set_risk_profiles(dict(aggressive=SAFE))
            self.feed(actor, 210)
            actor.set_risk_profiles(PROFILES)
            self.assertEqual(db.state.config.first_multiple, 1)
            self.assertEqual(db.state.plan.stop, 47500)
            self.assertEqual(db.state.plan.target, 100)
            self.assertEqual(db.state.config.leverage, 5)
            self.feed(actor, 220, 47400)
            actor.pulse(T + 321)
            actor.pulse(T + 322)
            self.assertFalse(db.state.plan)
            self.assertEqual(db.state.rounds[-1]["reason"], "STOP")
            self.assertEqual(db.state.config_version, 2)
            self.assertEqual(db.state.config.first_multiple, D("0.7"))
            self.assertEqual(db.state.config.contract_leverage, 40)
            self.assertEqual(db.state.config.exposure_hard, D("3.3"))
            self.assertEqual(db.state.config.adverse_limit, 5)
            actor.close(T + 350)
            self.assertTrue(db.verify())

    def test_style_switch_records_target_limits_and_restart_does_not_apply_twice(self):
        with Store(self.path, compact=True) as db:
            actor = self.actor(db)
            self.feed(actor, 0)
            actor.control("switch", T + 10)
            actor.close(T + 15)
        with patch("fly.runtime.preferences.read_preferences", side_effect=ValueError("damaged")):
            with self.assertRaisesRegex(ValueError, "damaged"):
                switch_strategy(self.root, "conservative", now=T + 20, paused=True)
        save_preferences(self.root, 0, profiles=PROFILES, review=None)
        switch_strategy(self.root, "conservative", now=T + 30, paused=True)
        with Store(self.path, compact=True) as db:
            actor = self.actor(db, 40)
            actor.settings = SessionSettings(actor, self.root, controlled=True)
            self.feed(actor, 50)
            self.assertEqual(db.state.mode, "PAUSED")
            self.assertFalse(actor.worker.requests)
            self.assertEqual(db.state.config_version, 2)
            self.assertEqual(db.state.config.adverse_limit, 2)
            self.assertEqual(db.state.config.first_multiple, D("0.1"))
            self.assertEqual(db.state.config.exposure_hard, D("0.55"))
            self.assertEqual(db.state.config.risk_target["value"], "0.004")
            actor.control("resume", T + 60)
            actor.pulse(T + 61)
            self.assertIn("首仓≤0.1倍", actor.worker.requests[0]["messages"][-1]["content"])
            actor.close(T + 70)
            self.assertTrue(db.verify())

    def test_switch_back_without_an_edit_keeps_original_custom_limits(self):
        self.initial = dict(payload("aggressive", **FAST), leverage="13")
        for at, target in ((0, "conservative"), (30, "aggressive")):
            with Store(self.path, compact=True) as db:
                actor = self.actor(db, at)
                actor.control("switch", T + at)
                actor.close(T + at + 1)
            switch_strategy(self.root, target, now=T + at + 10, paused=True)
        with Store(self.path, compact=True) as db:
            self.assertEqual(db.state.config.first_multiple, D("0.7"))
            self.assertEqual(db.state.config.exposure_target, D("3"))
            self.assertEqual(db.state.config.leverage, 13)
            self.assertEqual(db.state.config.risk_target["value"], "0.012")
            self.assertTrue(db.verify())
