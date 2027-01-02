"""Dashboard wave preferences on a real journal with an in-process model stub."""

from itertools import takewhile
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from fly.baseline.examples import T, _entry, _quote, _wait, _wave_path
from fly.market.candles import HOUR
from fly.market.model import canonical
from fly.runtime.options import ReviewOptions
from fly.runtime.preferences import preference_path, read_preferences, save_preferences
from fly.runtime.session import LiveSession
from fly.runtime.settings import SessionSettings
from fly.runtime.strategy import switch_strategy
from fly.runtime.worker import Completion
from fly.store import Store
from fly.strategies import payload
from tests.test_runtime_session import Controlled


class WavePreferenceTests(IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "account"
        self.path = self.root / "paper.sqlite"

    def save(self, revision, mode):
        return save_preferences(self.root, revision, profiles={}, review=None, wave_mode=mode)

    def start(self, store, *, mode=None, resume=0, controlled=True, plan=True, model="deepseek"):
        actor = LiveSession(store, Controlled(store), start_ms=T + resume, resume=bool(resume),
                            plan_mode=plan and not resume, wave_mode=mode, model=model,
                            payload=payload("aggressive"))
        actor.settings = SessionSettings(actor, self.root, controlled=controlled)
        return actor

    def warm(self, actor):
        for row in takewhile(lambda r: r["recv_ms"] == T, _wave_path()):
            actor.add(row)
        actor.pulse(T + 1)
        self.assertEqual(len(actor.worker.requests), 1)
        return actor.worker.requests[0]

    def answer(self, actor, ms, proposal):
        item = actor.worker.requests[-1]
        text = canonical(dict(id=item.get("proposal_id", item["id"]), **proposal))
        choice = dict(finish_reason="stop", message=dict(role="assistant", content=text))
        actor.worker.ready = Completion("d-" + item["snapshot_hash"], "CANDIDATE", choice)
        actor.pulse(T + ms)
        actor.pulse(T + ms + 1)
        self.assertIn(actor.log["result"]["outcome"], ("ACCEPTED", "APPROVED"))

    def test_old_file_merge_compare_and_swap_and_strict_modes(self):
        review = ReviewOptions(enabled=True)
        old = save_preferences(self.root, 0, profiles={}, review=review)
        path = preference_path(self.root)
        self.assertNotIn("wave_mode", json.loads(path.read_bytes()))
        self.assertIsNone(read_preferences(self.root).wave_mode)
        saved = self.save(1, "ASSIST")
        self.assertEqual((saved.revision, saved.epoch), (2, old.epoch))
        self.assertEqual(saved, self.save(2, "ASSIST"))
        with self.assertRaisesRegex(ValueError, "STALE_SETTINGS"):
            self.save(1, "OFF")
        for bad in ("", "assist", True, [], {}):
            with self.assertRaisesRegex(ValueError, "INVALID_WAVE_MODE"):
                self.save(2, bad)
        self.assertEqual(read_preferences(self.root), saved)
        edited = save_preferences(self.root, 2, profiles={}, review=ReviewOptions(enabled=False))
        self.assertEqual(edited.wave_mode, "ASSIST")
        path.write_text(json.dumps(json.loads(path.read_bytes()) | {"wave_mode": 1}))
        with self.assertRaisesRegex(ValueError, "INVALID_WAVE_MODE"):
            read_preferences(self.root)
        self.assertFalse(self.root.exists())

    async def test_preference_during_preview_preserves_cut_and_does_not_wake(self):
        self.save(0, "ASSIST")
        with Store(self.path, compact=True) as store:
            actor = self.start(store)
            item = self.warm(actor)
            original = item["wave"]["packet"]
            proposal = _entry(item, True)
            proposal.pop("trigger")
            pending = actor.pending
            self.save(1, "OFF")
            await actor.settings.refresh_preferences()
            self.assertIs(actor.pending, pending)
            self.assertFalse(actor.worker.cancelled)
            self.assertEqual(actor.worker.requests, [item])
            self.answer(actor, 10, dict(proposal, action="PREVIEW"))
            supplement = actor.worker.requests[-1]
            self.assertEqual(supplement["wave"], item["wave"])
            self.assertEqual(supplement["proposal_id"], item["proposal_id"])
            self.answer(actor, 20, proposal)
            actor.pulse(T + 1200)
            self.assertEqual(actor.state.plan.mandate["context"]["wave"], original)
            self.assertEqual([r["attribution"]["purpose"] for r in actor.worker.requests],
                             ["PLAN", "SUPPLEMENT", "HOLD"])
            self.assertNotIn("wave", actor.worker.requests[-1])
            actor.close(T + 1250)
            self.assertTrue(store.verify())

    async def test_idle_edit_does_not_advance_next_planning_request(self):
        with Store(self.path, compact=True) as store:
            actor = self.start(store)
            self.answer(actor, 10, _wait(self.warm(actor)))
            due = actor.plan_run.clock.next_due_ms
            self.save(0, "ASSIST")
            await actor.settings.refresh_preferences()
            self.assertEqual(actor.plan_run.clock.next_due_ms, due)
            self.assertEqual(due, T + HOUR // 2)
            for ms in (500, HOUR // 2 - 1, HOUR // 2):
                for row in _quote(ms, 49499):
                    actor.add(row)
                actor.pulse(T + ms + 1)
                self.assertEqual(len(actor.worker.requests), 1 if ms < HOUR // 2 else 2)
            self.assertEqual(actor.worker.requests[-1]["wave"]["mode"], "ASSIST")
            actor.close(T + HOUR // 2 + 3)
            self.assertTrue(store.verify())

    def test_enabling_before_hold_does_not_reinterpret_an_unassisted_entry(self):
        with Store(self.path, compact=True) as store:
            actor = self.start(store)
            item = self.warm(actor)
            proposal = _entry(item, True)
            proposal.pop("trigger")
            self.answer(actor, 10, proposal)
            # Save after authorization. The normal ENTRY dispatch must see
            # the edit even before the background watcher gets a turn.
            self.save(0, "ASSIST")
            actor.pulse(T + 1200)
            self.assertEqual(actor.plan_run.clock.wave_mode, "ASSIST")
            self.assertEqual(len(actor.worker.requests), 2)
            hold = actor.worker.requests[-1]
            self.assertNotIn("wave", actor.state.plan.mandate["context"])
            self.assertNotIn("wave", hold)
            self.assertNotIn("wave_refs", hold["management"])
            self.assertEqual(actor.log["frame"]["wave"]["mode"], "RECORD")
            self.answer(actor, 1300, _wait(hold))
            actor.close(T + 1320)
            self.assertTrue(store.verify())

    def test_switch_keeps_only_mode_and_start_applies_newer_preference(self):
        with Store(self.path, compact=True) as store:
            actor = self.start(store, mode="ASSIST")
            self.answer(actor, 10, _wait(self.warm(actor)))
            actor.control("stop", T + 20)
            actor.close(T + 30)
        switch_strategy(self.root, "conservative", now=T + 40, paused=False)
        with Store(self.path, compact=True) as store:
            self.assertEqual(store.decision_checkpoint()["runtime"]["plan_clock"], {"wave_mode": "ASSIST"})
            self.save(0, "RECORD")
            actor = self.start(store, resume=100)
            self.assertEqual(actor.trader, "conservative")
            self.assertEqual(actor.plan_run.clock.wave_mode, "RECORD")
            actor.close(T + 110)
            self.assertEqual(store.decision_checkpoint()["runtime"]["plan_clock"]["wave_mode"], "RECORD")
            self.assertFalse(actor.worker.requests)
            self.assertTrue(store.verify())

    def test_local_mock_legacy_and_baseline_ignore_wave_edits(self):
        self.save(0, "ASSIST")
        for i, kwargs in enumerate((dict(controlled=False), dict(model="mock"), dict(plan=False))):
            with self.subTest(kwargs=kwargs), Store(self.root / f"{i}.sqlite", compact=True) as store:
                actor = self.start(store, **kwargs)
                if actor.plan_run:
                    self.assertEqual(actor.plan_run.clock.wave_mode, "OFF")
                    if actor.model == "mock":
                        actor.plan_run.set_baseline("A")
                        self.save(1, "RECORD")
                        self.assertTrue(actor.settings.sync_for_entry())
                        self.assertEqual(actor.plan_run.clock.wave_mode, "OFF")
                else:
                    self.assertFalse(kwargs["plan"])
                actor.close(T + 20)
